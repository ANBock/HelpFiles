#!/usr/bin/env python3
"""
Network Traffic Inspector
Records HTTP traffic in a headed Playwright browser session, correlates every
request/response with the UI interaction that triggered it (click, form submit,
navigation), detects cross-request data-flow dependencies (where a value from
one response reappears in a later request header or body), and writes:

  session_data.json  – full machine-readable capture
  report.html        – interactive report: sidebar timeline, JSON viewer,
                       curl-command generator, dependency badges

Usage
-----
  python network_inspector.py https://example.com
  python network_inspector.py https://example.com --output ./sessions
  python network_inspector.py https://example.com --headless
  python network_inspector.py https://example.com --slow-mo 200

End a session: close the browser window **or** press Ctrl+C.
"""

import asyncio
import json
import signal
import sys
import time
import argparse
import urllib.parse
from pathlib import Path
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

try:
    from playwright.async_api import async_playwright
except ImportError:
    print("playwright is not installed.")
    print("Run: pip install playwright && playwright install chromium")
    sys.exit(1)


# ─────────────────────────────────────────────────────────────────────────────
# JavaScript injected into every page frame to track UI interactions
# ─────────────────────────────────────────────────────────────────────────────

_TRACKER_JS = r"""
(function () {
    if (window.__niActive) return;
    window.__niActive = true;
    window.__niEvents = [];

    function xpathOf(el) {
        if (!el || el.nodeType !== 1) return '';
        if (el.id) return '//*[@id="' + el.id.replace(/"/g, '\\"') + '"]';
        const parts = [];
        for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
            let idx = 1;
            for (let s = n.previousElementSibling; s; s = s.previousElementSibling)
                if (s.tagName === n.tagName) idx++;
            parts.unshift(n.tagName.toLowerCase() + '[' + idx + ']');
        }
        return '/' + parts.join('/');
    }

    function elInfo(el) {
        if (!el) return null;
        const ic = el.closest(
            'a, button, input, select, textarea, [role="button"], [role="link"], ' +
            '[role="menuitem"], [role="tab"], [onclick]'
        ) || el;
        return {
            tag:        ic.tagName.toLowerCase(),
            id:         ic.id || null,
            cls:        (ic.className || '').toString().replace(/\s+/g, ' ').trim().substring(0, 150),
            text:       (ic.innerText || ic.textContent || '').trim().substring(0, 300),
            href:       ic.href || null,
            inputType:  ic.type || null,
            name:       ic.name || null,
            value:      (ic.value || '').substring(0, 150),
            placeholder:ic.placeholder || null,
            ariaLabel:  ic.getAttribute('aria-label'),
            outerHTML:  ic.outerHTML.substring(0, 800),
            xpath:      xpathOf(ic),
        };
    }

    document.addEventListener('click', function (e) {
        window.__niEvents.push({ type: 'click', ts: Date.now(), element: elInfo(e.target) });
    }, true);

    document.addEventListener('submit', function (e) {
        const fd = {};
        try { new FormData(e.target).forEach(function (v, k) { fd[k] = String(v).substring(0, 200); }); }
        catch (_) {}
        window.__niEvents.push({ type: 'submit', ts: Date.now(), element: elInfo(e.target), formData: fd });
    }, true);

    document.addEventListener('change', function (e) {
        const t = e.target.tagName.toLowerCase();
        if (t === 'input' || t === 'select' || t === 'textarea')
            window.__niEvents.push({ type: 'change', ts: Date.now(), element: elInfo(e.target) });
    }, true);
})();
"""


# ─────────────────────────────────────────────────────────────────────────────
# Data models
# ─────────────────────────────────────────────────────────────────────────────

_SKIP_REQ_HEADERS = frozenset({
    'accept-encoding', 'connection', ':authority', ':method', ':path', ':scheme',
    'sec-fetch-dest', 'sec-fetch-mode', 'sec-fetch-site', 'sec-ch-ua',
    'sec-ch-ua-mobile', 'sec-ch-ua-platform',
})

_STATIC_RESOURCE_TYPES = frozenset({'image', 'stylesheet', 'font', 'media', 'ping', 'manifest'})

_seq_counter = 0


def _next() -> int:
    global _seq_counter
    _seq_counter += 1
    return _seq_counter


class RequestRecord:
    """One HTTP request/response pair."""

    def __init__(self, request, interaction_id: Optional[str]):
        self.seq: int = _next()
        self.id: str = f"req_{self.seq:04d}"
        self.interaction_id = interaction_id
        self.mono_ts: float = time.monotonic()
        self.wall_ts: str = datetime.now().isoformat()

        self.url: str = request.url
        self.method: str = request.method
        self.resource_type: str = request.resource_type
        self.request_headers: Dict[str, str] = dict(request.headers)

        self.request_body_raw: Optional[str] = None
        self.request_body: Any = None
        self.request_body_type: Optional[str] = None  # json | form | text

        self.response_status: Any = None
        self.response_headers: Dict[str, str] = {}
        self.response_content_type: Optional[str] = None
        self.response_body_raw: Optional[str] = None
        self.response_json: Any = None
        self.failure_reason: Optional[str] = None

        self.data_dependencies: List[Dict] = []

        self._parse_request_body(request)

    # ── Body parsing ──────────────────────────────────────────────────────

    def _parse_request_body(self, request) -> None:
        try:
            raw = request.post_data
        except Exception:
            raw = None
        if not raw:
            return
        self.request_body_raw = raw
        ct = self.request_headers.get('content-type', '')

        if 'json' in ct:
            try:
                self.request_body = json.loads(raw)
                self.request_body_type = 'json'
                return
            except Exception:
                pass

        if 'form' in ct or 'urlencoded' in ct:
            try:
                self.request_body = dict(urllib.parse.parse_qsl(raw))
                self.request_body_type = 'form'
                return
            except Exception:
                pass

        # Fallback: try JSON anyway (some APIs omit content-type)
        try:
            self.request_body = json.loads(raw)
            self.request_body_type = 'json'
        except Exception:
            self.request_body = raw
            self.request_body_type = 'text'

    # ── Helpers ───────────────────────────────────────────────────────────

    def is_api_call(self) -> bool:
        if self.resource_type in _STATIC_RESOURCE_TYPES:
            return False
        if self.resource_type in ('xhr', 'fetch'):
            return True
        ct = self.response_content_type or ''
        if 'json' in ct:
            return True
        if 'javascript' in ct or 'css' in ct or 'html' in ct:
            return False
        return False

    def to_curl(self) -> str:
        parts: List[str] = ['curl']
        if self.method != 'GET':
            parts += ['-X', self.method]
        for k, v in self.request_headers.items():
            if k.lower() in _SKIP_REQ_HEADERS:
                continue
            ev = v.replace("'", "'\\''")
            parts += ['-H', f"'{k}: {ev}'"]
        if self.request_body_raw:
            flag = '--data-raw' if self.request_body_type == 'json' else '--data'
            eb = self.request_body_raw.replace("'", "'\\''")
            parts += [flag, f"'{eb}'"]
        eu = self.url.replace("'", "'\\''")
        parts.append(f"'{eu}'")
        return ' \\\n  '.join(parts)

    def to_dict(self) -> Dict:
        return {
            'id': self.id,
            'seq': self.seq,
            'interaction_id': self.interaction_id,
            'timestamp': self.wall_ts,
            'url': self.url,
            'method': self.method,
            'resource_type': self.resource_type,
            'is_api_call': self.is_api_call(),
            'request_headers': self.request_headers,
            'request_body_type': self.request_body_type,
            'request_body': self.request_body,
            'response_status': self.response_status,
            'response_headers': self.response_headers,
            'response_content_type': self.response_content_type,
            'response_json': self.response_json,
            'response_body_raw': (
                self.response_body_raw if self.response_json is None else None
            ),
            'data_dependencies': self.data_dependencies,
            'curl': self.to_curl(),
            'failure_reason': self.failure_reason,
        }


class InteractionRecord:
    """A user action (click, submit, navigate, …) and the request IDs it caused."""

    def __init__(self, itype: str, element: Optional[Dict] = None):
        self.seq: int = _next()
        self.id: str = f"int_{self.seq:04d}"
        self.type: str = itype
        self.element = element
        self.mono_ts: float = time.monotonic()
        self.wall_ts: str = datetime.now().isoformat()
        self.request_ids: List[str] = []

    def label(self) -> str:
        if self.type == 'navigate' and self.element:
            return self.element.get('url', 'navigate')
        if self.element:
            return (
                self.element.get('text')
                or self.element.get('ariaLabel')
                or self.element.get('href')
                or self.element.get('tag')
                or self.type
            )
        return self.type

    def to_dict(self) -> Dict:
        return {
            'id': self.id,
            'seq': self.seq,
            'type': self.type,
            'element': self.element,
            'timestamp': self.wall_ts,
            'request_ids': self.request_ids,
        }


# ─────────────────────────────────────────────────────────────────────────────
# Data-flow analysis
# ─────────────────────────────────────────────────────────────────────────────

_NOISE_VALUES = frozenset({
    'application/json', 'text/html', 'text/plain', 'text/javascript',
    'en-US', 'en', 'utf-8', 'UTF-8', 'no-cache', 'no-store',
    'must-revalidate', '*/*', 'keep-alive', 'close',
    'gzip, deflate, br', 'gzip', 'same-origin', 'cors',
    'navigate', 'document', 'script', 'empty', 'XMLHttpRequest',
    '0', '1', 'true', 'false', 'null',
})


def _extract_leaves(obj: Any, path: str = '$') -> List[Tuple[str, str]]:
    """Yield (json_path, str_value) for every leaf string/int in a JSON structure."""
    results: List[Tuple[str, str]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            results.extend(_extract_leaves(v, f"{path}.{k}"))
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:100]):
            results.extend(_extract_leaves(v, f"{path}[{i}]"))
    elif isinstance(obj, str) and len(obj) >= 12 and obj not in _NOISE_VALUES:
        results.append((path, obj))
    elif isinstance(obj, int) and abs(obj) > 9999:
        results.append((path, str(obj)))
    return results


def analyze_data_flow(requests: List[RequestRecord]) -> None:
    """
    For each request, find values in its headers/body that appeared in an
    earlier response's JSON.  Updates `data_dependencies` on each record.
    """
    seen: Dict[str, Tuple[str, str]] = {}  # value -> (req_id, json_path)

    for record in requests:
        # ── Check request headers ──────────────────────────────────────────
        for hname, hval in record.request_headers.items():
            if hname.lower() in _SKIP_REQ_HEADERS:
                continue
            if len(hval) < 12 or hval in _NOISE_VALUES:
                continue
            # Strip "Bearer " prefix before matching
            candidates = [hval]
            if hval.lower().startswith('bearer '):
                candidates.append(hval[7:])
            for cand in candidates:
                if cand in seen:
                    src_req, src_path = seen[cand]
                    record.data_dependencies.append({
                        'value_preview': cand[:80] + ('…' if len(cand) > 80 else ''),
                        'used_in': f"request header: {hname}",
                        'source_request_id': src_req,
                        'source_json_path': src_path,
                    })
                    break

        # ── Check request body ─────────────────────────────────────────────
        if isinstance(record.request_body, (dict, list)):
            for path, val in _extract_leaves(record.request_body):
                if val in seen:
                    src_req, src_path = seen[val]
                    record.data_dependencies.append({
                        'value_preview': val[:80] + ('…' if len(val) > 80 else ''),
                        'used_in': f"request body: {path}",
                        'source_request_id': src_req,
                        'source_json_path': src_path,
                    })

        # ── Harvest response values for future lookups ─────────────────────
        if record.response_json is not None:
            for path, val in _extract_leaves(record.response_json):
                if val not in seen:
                    seen[val] = (record.id, path)


# ─────────────────────────────────────────────────────────────────────────────
# Core inspector
# ─────────────────────────────────────────────────────────────────────────────

class NetworkInspector:
    _ATTRIBUTION_WINDOW = 3.0  # seconds after UI event to attribute requests to it

    def __init__(self, output_dir: Path):
        self.output_dir = output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)

        self._interactions: List[InteractionRecord] = []
        self._requests: Dict[int, RequestRecord] = {}   # id(playwright req) -> record
        self._current: Optional[InteractionRecord] = None
        self._current_ts: float = 0.0
        self._poll_task: Optional[asyncio.Task] = None

    # ── Attach ────────────────────────────────────────────────────────────

    async def attach(self, page) -> None:
        await page.add_init_script(_TRACKER_JS)
        page.on('request', self._on_request)
        page.on('response', self._on_response)
        page.on('requestfailed', self._on_fail)
        page.on('framenavigated', self._on_navigate)
        self._poll_task = asyncio.create_task(self._poll_ui(page))

    # ── UI-event polling ──────────────────────────────────────────────────

    async def _poll_ui(self, page) -> None:
        while True:
            try:
                events = await page.evaluate(
                    "() => { const ev = window.__niEvents||[]; "
                    "window.__niEvents = []; return ev; }"
                )
                for ev in events:
                    self._handle_ui_event(ev)
            except Exception:
                pass
            await asyncio.sleep(0.05)

    def _handle_ui_event(self, ev: Dict) -> None:
        itype = ev.get('type', 'click')
        element = ev.get('element') or {}
        if ev.get('formData'):
            element = dict(element)
            element['formData'] = ev['formData']
        interaction = InteractionRecord(itype, element)
        self._interactions.append(interaction)
        self._current = interaction
        self._current_ts = time.monotonic()
        print(f"  [{itype.upper():8}] {interaction.label()[:90]}")

    # ── Playwright event handlers ─────────────────────────────────────────

    def _active_interaction(self) -> Optional[InteractionRecord]:
        if (self._current and
                (time.monotonic() - self._current_ts) < self._ATTRIBUTION_WINDOW):
            return self._current
        return None

    def _on_request(self, request) -> None:
        interaction = self._active_interaction()
        if interaction is None:
            # Attribute to last interaction (or create a synthetic page_load group)
            if not self._interactions:
                interaction = InteractionRecord('page_load', {'url': request.url})
                self._interactions.append(interaction)
                self._current = interaction
                self._current_ts = time.monotonic()
            else:
                interaction = self._interactions[-1]

        record = RequestRecord(request, interaction.id)
        self._requests[id(request)] = record
        interaction.request_ids.append(record.id)

        if request.resource_type in ('xhr', 'fetch', 'document'):
            print(f"    ↑ {request.method:6} {record.url[:110]}")

    async def _on_response(self, response) -> None:
        record = self._requests.get(id(response.request))
        if record is None:
            return

        record.response_status = response.status
        record.response_headers = dict(response.headers)
        ct = response.headers.get('content-type', '')
        record.response_content_type = ct

        # Read body for XHR/Fetch and anything that looks like JSON
        read_body = (
            response.request.resource_type in ('xhr', 'fetch')
            or 'json' in ct
        )
        if read_body:
            try:
                raw_bytes = await response.body()
                text = raw_bytes.decode('utf-8', errors='replace')
                record.response_body_raw = text
                # Parse as JSON if content-type says so, or if body looks like JSON
                if 'json' in ct or text.lstrip()[:1] in ('{', '['):
                    try:
                        record.response_json = json.loads(text)
                    except Exception:
                        pass
            except Exception:
                pass

        if response.request.resource_type in ('xhr', 'fetch', 'document'):
            suffix = ' [JSON]' if record.response_json is not None else ''
            print(f"    ↓ {response.status}   {record.url[:110]}{suffix}")

    def _on_fail(self, request) -> None:
        record = self._requests.get(id(request))
        if record:
            try:
                record.failure_reason = str(request.failure)
            except Exception:
                pass
            record.response_status = 'FAILED'

    def _on_navigate(self, frame) -> None:
        if frame.parent_frame is not None:
            return  # ignore sub-frame navigations
        interaction = InteractionRecord('navigate', {'url': frame.url})
        self._interactions.append(interaction)
        self._current = interaction
        self._current_ts = time.monotonic()
        print(f"  [NAVIGATE ] {frame.url[:100]}")

    # ── Save ──────────────────────────────────────────────────────────────

    def finish(self) -> None:
        if self._poll_task:
            self._poll_task.cancel()

        all_reqs = sorted(self._requests.values(), key=lambda r: r.seq)

        print(f"\n[Inspector] {len(all_reqs)} requests · "
              f"{len(self._interactions)} interactions captured")
        print("[Inspector] Analysing data-flow dependencies…")
        analyze_data_flow(all_reqs)

        api_count = sum(1 for r in all_reqs if r.is_api_call())
        json_count = sum(1 for r in all_reqs if r.response_json is not None)
        dep_count = sum(len(r.data_dependencies) for r in all_reqs)

        session: Dict = {
            'captured_at': datetime.now().isoformat(),
            'stats': {
                'total_requests': len(all_reqs),
                'api_requests': api_count,
                'json_responses': json_count,
                'total_interactions': len(self._interactions),
                'data_dependencies_found': dep_count,
            },
            'interactions': [i.to_dict() for i in self._interactions],
            'requests': [r.to_dict() for r in all_reqs],
        }

        json_path = self.output_dir / 'session_data.json'
        with open(json_path, 'w', encoding='utf-8') as fh:
            json.dump(session, fh, indent=2, default=str)

        html_path = self.output_dir / 'report.html'
        with open(html_path, 'w', encoding='utf-8') as fh:
            fh.write(_render_html(session))

        print(f"\n[Inspector] Output → {self.output_dir}/")
        print(f"  session_data.json  ({json_path.stat().st_size // 1024} KB)")
        print(f"  report.html        (open in a browser)")
        print(f"\n  API calls:           {api_count}")
        print(f"  JSON responses:      {json_count}")
        print(f"  Data dependencies:   {dep_count}")


# ─────────────────────────────────────────────────────────────────────────────
# HTML report
# ─────────────────────────────────────────────────────────────────────────────

def _render_html(session: Dict) -> str:
    data_js = json.dumps(session, ensure_ascii=False, default=str)
    captured = session.get('captured_at', '')[:19].replace('T', ' ')
    stats = session.get('stats', {})

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Network Inspector — {captured}</title>
<style>
*, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}

:root {{
  --bg:       #1e1e1e;
  --panel:    #252526;
  --border:   #3c3c3c;
  --text:     #cccccc;
  --dim:      #8a8a8a;
  --accent:   #569cd6;
  --str:      #ce9178;
  --key:      #9cdcfe;
  --num:      #b5cea8;
  --bool:     #569cd6;
  --null:     #808080;
  --get:      #4ec9b0;
  --post:     #dcdcaa;
  --put:      #c586c0;
  --delete:   #f44747;
  --patch:    #c586c0;
  --ok:       #4ec9b0;
  --warn:     #dcdcaa;
  --err:      #f44747;
}}

html, body {{ height: 100%; overflow: hidden; background: var(--bg); color: var(--text);
              font-family: 'Segoe UI', system-ui, sans-serif; font-size: 13px; }}

/* ── Layout ── */
#app {{ display: flex; flex-direction: column; height: 100%; }}

header {{
  flex-shrink: 0; background: #333; border-bottom: 1px solid var(--border);
  padding: 6px 14px; display: flex; align-items: center; gap: 18px;
}}
header h1 {{ font-size: 14px; font-weight: 600; color: #fff; }}
.stat-chip {{ background: var(--panel); border: 1px solid var(--border);
              border-radius: 4px; padding: 2px 8px; font-size: 11px; color: var(--dim); }}
.stat-chip b {{ color: var(--text); }}

#body {{ flex: 1; display: flex; overflow: hidden; }}

/* ── Sidebar ── */
#sidebar {{
  width: 360px; min-width: 240px; flex-shrink: 0;
  border-right: 1px solid var(--border);
  display: flex; flex-direction: column; overflow: hidden;
}}

#sidebar-controls {{
  flex-shrink: 0; padding: 8px 10px; border-bottom: 1px solid var(--border);
  display: flex; flex-direction: column; gap: 6px;
}}
#url-filter {{
  width: 100%; background: var(--bg); border: 1px solid var(--border);
  border-radius: 3px; color: var(--text); padding: 4px 8px; font-size: 12px;
  outline: none;
}}
#url-filter:focus {{ border-color: var(--accent); }}

.toggle-row {{ display: flex; gap: 10px; align-items: center; }}
.toggle-row label {{ font-size: 11px; color: var(--dim); cursor: pointer;
                     display: flex; align-items: center; gap: 4px; }}
.toggle-row input {{ accent-color: var(--accent); cursor: pointer; }}

#interaction-list {{
  flex: 1; overflow-y: auto; padding-bottom: 20px;
}}
#interaction-list::-webkit-scrollbar {{ width: 6px; }}
#interaction-list::-webkit-scrollbar-track {{ background: transparent; }}
#interaction-list::-webkit-scrollbar-thumb {{ background: var(--border); border-radius: 3px; }}

.int-group {{ border-bottom: 1px solid var(--border); }}

.int-header {{
  padding: 6px 10px; cursor: pointer; display: flex; align-items: center;
  gap: 6px; user-select: none;
}}
.int-header:hover {{ background: rgba(255,255,255,0.04); }}
.int-header.active {{ background: rgba(86,156,214,0.12); }}

.int-arrow {{ color: var(--dim); font-size: 10px; width: 10px; flex-shrink: 0; }}
.int-type {{
  font-size: 9px; font-weight: 700; padding: 1px 5px; border-radius: 3px;
  flex-shrink: 0; letter-spacing: 0.5px; text-transform: uppercase;
}}
.int-type.click      {{ background: #1a3a5c; color: #4ec9b0; }}
.int-type.navigate   {{ background: #3a2a1a; color: #dcdcaa; }}
.int-type.submit     {{ background: #2a1a3a; color: #c586c0; }}
.int-type.change     {{ background: #1a2a1a; color: #6a9955; }}
.int-type.page_load  {{ background: #222;    color: var(--dim); }}

.int-label {{
  flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  font-size: 12px; color: var(--text);
}}
.req-badge {{
  font-size: 10px; background: var(--panel); border: 1px solid var(--border);
  border-radius: 10px; padding: 0 6px; color: var(--dim); flex-shrink: 0;
}}

.req-group {{ padding-left: 10px; }}
.req-group.collapsed {{ display: none; }}

.req-item {{
  padding: 3px 10px 3px 8px; cursor: pointer; display: flex; align-items: center;
  gap: 6px; border-left: 2px solid transparent; user-select: none;
}}
.req-item:hover {{ background: rgba(255,255,255,0.04); }}
.req-item.selected {{ background: rgba(86,156,214,0.15); border-left-color: var(--accent); }}

.method {{
  font-size: 9px; font-weight: 700; width: 38px; text-align: center;
  border-radius: 2px; padding: 1px 0; flex-shrink: 0; letter-spacing: 0.3px;
}}
.method.get    {{ color: var(--get);    border: 1px solid var(--get); }}
.method.post   {{ color: var(--post);   border: 1px solid var(--post); }}
.method.put    {{ color: var(--put);    border: 1px solid var(--put); }}
.method.delete {{ color: var(--delete); border: 1px solid var(--delete); }}
.method.patch  {{ color: var(--patch);  border: 1px solid var(--patch); }}
.method.other  {{ color: var(--dim);    border: 1px solid var(--dim); }}

.req-path {{
  flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  font-family: 'Consolas', 'Courier New', monospace; font-size: 11px; color: var(--dim);
}}
.req-item.api-call .req-path {{ color: var(--text); }}

.status-badge {{
  font-size: 10px; flex-shrink: 0; font-family: monospace;
}}
.status-2 {{ color: var(--ok); }}
.status-3 {{ color: var(--warn); }}
.status-4, .status-5, .status-fail {{ color: var(--err); }}

.dep-dot {{ color: #c586c0; font-size: 11px; flex-shrink: 0; }}

/* ── Detail panel ── */
#detail {{
  flex: 1; display: flex; flex-direction: column; overflow: hidden;
}}

#empty-state {{
  display: flex; align-items: center; justify-content: center;
  height: 100%; color: var(--dim); font-size: 14px; flex-direction: column; gap: 8px;
}}

/* ── Tabs ── */
#tab-bar {{
  flex-shrink: 0; display: flex; border-bottom: 1px solid var(--border);
  background: var(--panel); padding: 0 6px;
}}
.tab {{
  padding: 8px 14px; cursor: pointer; font-size: 12px; color: var(--dim);
  border-bottom: 2px solid transparent; user-select: none; white-space: nowrap;
}}
.tab:hover {{ color: var(--text); }}
.tab.active {{ color: var(--accent); border-bottom-color: var(--accent); }}
.tab .badge {{
  background: #3a2a4a; color: #c586c0; border-radius: 8px;
  padding: 0 5px; font-size: 10px; margin-left: 4px;
}}

#tab-content {{ flex: 1; overflow-y: auto; padding: 14px 16px; }}
#tab-content::-webkit-scrollbar {{ width: 6px; }}
#tab-content::-webkit-scrollbar-track {{ background: transparent; }}
#tab-content::-webkit-scrollbar-thumb {{ background: var(--border); border-radius: 3px; }}

/* ── Detail sections ── */
.section-title {{
  font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.8px;
  color: var(--dim); margin-bottom: 8px; margin-top: 16px;
}}
.section-title:first-child {{ margin-top: 0; }}

.kv-table {{ width: 100%; border-collapse: collapse; }}
.kv-table td {{ padding: 3px 8px; font-size: 12px; font-family: monospace; vertical-align: top; }}
.kv-table td:first-child {{
  color: var(--key); width: 35%; word-break: break-all;
  border-right: 1px solid var(--border);
}}
.kv-table td:last-child {{ color: var(--str); word-break: break-all; }}
.kv-table tr:nth-child(even) td {{ background: rgba(255,255,255,0.02); }}

.overview-grid {{
  display: grid; grid-template-columns: 140px 1fr; gap: 6px 12px;
  font-size: 12px;
}}
.overview-grid .label {{ color: var(--dim); }}
.overview-grid .value {{ font-family: monospace; word-break: break-all; }}
.overview-grid .value.url {{ color: var(--accent); }}

/* ── JSON viewer ── */
.json-wrap {{
  background: #1a1a1a; border: 1px solid var(--border); border-radius: 4px;
  padding: 10px 12px; overflow: auto; font-family: 'Consolas', 'Courier New', monospace;
  font-size: 12px; line-height: 1.6; white-space: pre;
}}
.json-key  {{ color: var(--key); }}
.json-str  {{ color: var(--str); }}
.json-num  {{ color: var(--num); }}
.json-bool {{ color: var(--bool); }}
.json-null {{ color: var(--null); }}

/* ── cURL block ── */
.curl-wrap {{
  position: relative;
}}
.curl-code {{
  background: #1a1a1a; border: 1px solid var(--border); border-radius: 4px;
  padding: 10px 12px; font-family: 'Consolas', 'Courier New', monospace;
  font-size: 12px; white-space: pre-wrap; word-break: break-all; line-height: 1.7;
  color: #abb2bf;
}}
.copy-btn {{
  position: absolute; top: 8px; right: 8px;
  background: var(--panel); border: 1px solid var(--border); color: var(--text);
  border-radius: 3px; padding: 3px 10px; cursor: pointer; font-size: 11px;
}}
.copy-btn:hover {{ background: var(--border); }}
.copy-btn.copied {{ color: var(--ok); border-color: var(--ok); }}

/* ── Dependencies ── */
.dep-item {{
  background: #1a1a1a; border: 1px solid var(--border); border-radius: 4px;
  padding: 10px 12px; margin-bottom: 10px;
}}
.dep-item .dep-used-in {{
  font-family: monospace; font-size: 12px; color: #c586c0; margin-bottom: 4px;
}}
.dep-item .dep-value {{
  font-family: monospace; font-size: 11px; color: var(--str);
  background: rgba(206,145,120,0.1); border-radius: 3px; padding: 1px 6px;
  word-break: break-all; display: inline-block; margin-bottom: 6px;
}}
.dep-item .dep-source {{
  font-size: 11px; color: var(--dim);
}}
.dep-item .dep-source a {{
  color: var(--accent); cursor: pointer; text-decoration: underline;
}}
.dep-src-path {{ color: var(--num); font-family: monospace; }}

/* ── Misc ── */
.no-data {{ color: var(--dim); font-style: italic; font-size: 12px; }}
</style>
</head>
<body>
<div id="app">
  <header>
    <h1>Network Inspector</h1>
    <span class="stat-chip">Captured <b>{captured}</b></span>
    <span class="stat-chip">Requests <b>{stats.get('total_requests', 0)}</b></span>
    <span class="stat-chip">API <b>{stats.get('api_requests', 0)}</b></span>
    <span class="stat-chip">JSON responses <b>{stats.get('json_responses', 0)}</b></span>
    <span class="stat-chip">Dependencies <b>{stats.get('data_dependencies_found', 0)}</b></span>
  </header>
  <div id="body">
    <aside id="sidebar">
      <div id="sidebar-controls">
        <input id="url-filter" type="text" placeholder="Filter by URL or method…" autocomplete="off">
        <div class="toggle-row">
          <label><input type="checkbox" id="chk-api-only" checked> API / XHR only</label>
          <label><input type="checkbox" id="chk-expand-all"> Expand all</label>
        </div>
      </div>
      <div id="interaction-list"></div>
    </aside>
    <main id="detail">
      <div id="empty-state">
        <div>☝ Select a request from the sidebar</div>
        <div style="font-size:11px">API calls are highlighted; ● marks data dependencies</div>
      </div>
    </main>
  </div>
</div>

<script>
const SESSION = {data_js};

// ── Lookup maps ──────────────────────────────────────────────────────────────

const reqById  = {{}};
SESSION.requests.forEach(r => reqById[r.id] = r);

const intById  = {{}};
SESSION.interactions.forEach(i => intById[i.id] = i);

// Which requests belong to each interaction (order preserved)
const reqsByInt = {{}};
SESSION.interactions.forEach(i => reqsByInt[i.id] = []);
SESSION.requests.forEach(r => {{
  if (r.interaction_id && reqsByInt[r.interaction_id] !== undefined)
    reqsByInt[r.interaction_id].push(r);
}});

// ── State ────────────────────────────────────────────────────────────────────

let selectedReqId  = null;
let activeTab      = 'overview';
let expandedGroups = {{}};        // intId -> bool

function getFilter() {{
  return document.getElementById('url-filter').value.trim().toLowerCase();
}}
function apiOnly() {{
  return document.getElementById('chk-api-only').checked;
}}
function expandAll() {{
  return document.getElementById('chk-expand-all').checked;
}}

// ── Helpers ──────────────────────────────────────────────────────────────────

function escHtml(s) {{
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}}

function urlPath(url) {{
  try {{
    const u = new URL(url);
    return u.pathname + (u.search ? u.search : '');
  }} catch {{ return url; }}
}}

function methodClass(m) {{
  const map = {{GET:'get', POST:'post', PUT:'put', DELETE:'delete', PATCH:'patch'}};
  return map[m] || 'other';
}}

function statusClass(s) {{
  if (!s || s === 'FAILED') return 'status-fail';
  const n = parseInt(s);
  if (n >= 500) return 'status-5';
  if (n >= 400) return 'status-4';
  if (n >= 300) return 'status-3';
  return 'status-2';
}}

function intLabel(interaction) {{
  if (!interaction.element) return interaction.type;
  const el = interaction.element;
  return el.text || el.ariaLabel || el.href || el.tag || interaction.type;
}}

function syntaxJSON(obj) {{
  const str = JSON.stringify(obj, null, 2);
  return str.replace(
    /("(\\\\u[a-fA-F0-9]{{4}}|\\\\[^u]|[^\\\\"])*"(\\s*:)?|\\b(true|false|null)\\b|-?\\d+(?:\\.\\d*)?(?:[eE][+\\-]?\\d+)?)/g,
    function(m) {{
      let cls = 'json-num';
      if (/^"/.test(m)) {{
        cls = /:$/.test(m) ? 'json-key' : 'json-str';
      }} else if (/true|false/.test(m)) {{
        cls = 'json-bool';
      }} else if (/null/.test(m)) {{
        cls = 'json-null';
      }}
      return '<span class="' + cls + '">' + escHtml(m) + '</span>';
    }}
  );
}}

// ── Sidebar ──────────────────────────────────────────────────────────────────

function renderSidebar() {{
  const list = document.getElementById('interaction-list');
  const filter = getFilter();
  const apiFilter = apiOnly();
  const forceExpand = expandAll();
  list.innerHTML = '';

  SESSION.interactions.forEach(interaction => {{
    let reqs = reqsByInt[interaction.id] || [];
    if (apiFilter) reqs = reqs.filter(r => r.is_api_call);
    if (filter) reqs = reqs.filter(r =>
      r.url.toLowerCase().includes(filter) ||
      r.method.toLowerCase().includes(filter)
    );
    if (reqs.length === 0) return;

    const isExpanded = forceExpand || expandedGroups[interaction.id] !== false;

    const group = document.createElement('div');
    group.className = 'int-group';

    const hdr = document.createElement('div');
    hdr.className = 'int-header' + (interaction.id === (selectedReqId && reqById[selectedReqId]?.interaction_id) ? ' active' : '');
    hdr.innerHTML =
      '<span class="int-arrow">' + (isExpanded ? '▾' : '▸') + '</span>' +
      '<span class="int-type ' + escHtml(interaction.type) + '">' + escHtml(interaction.type) + '</span>' +
      '<span class="int-label">' + escHtml(intLabel(interaction).substring(0, 80)) + '</span>' +
      '<span class="req-badge">' + reqs.length + '</span>';

    const reqGroup = document.createElement('div');
    reqGroup.className = 'req-group' + (isExpanded ? '' : ' collapsed');

    hdr.addEventListener('click', () => {{
      expandedGroups[interaction.id] = reqGroup.classList.contains('collapsed');
      renderSidebar();
    }});

    reqs.forEach(req => {{
      const item = document.createElement('div');
      item.className = 'req-item' +
        (req.is_api_call ? ' api-call' : '') +
        (req.id === selectedReqId ? ' selected' : '');
      item.dataset.id = req.id;
      const hasDeps = req.data_dependencies && req.data_dependencies.length > 0;
      item.innerHTML =
        '<span class="method ' + methodClass(req.method) + '">' + escHtml(req.method) + '</span>' +
        '<span class="req-path">' + escHtml(urlPath(req.url)) + '</span>' +
        '<span class="status-badge ' + statusClass(req.response_status) + '">' + escHtml(req.response_status ?? '') + '</span>' +
        (hasDeps ? '<span class="dep-dot" title="Has data dependencies">●</span>' : '');
      item.addEventListener('click', e => {{ e.stopPropagation(); selectReq(req.id); }});
      reqGroup.appendChild(item);
    }});

    group.appendChild(hdr);
    group.appendChild(reqGroup);
    list.appendChild(group);
  }});
}}

// ── Detail panel ─────────────────────────────────────────────────────────────

function selectReq(id) {{
  selectedReqId = id;
  activeTab = 'overview';
  renderSidebar();
  renderDetail();
}}

function renderDetail() {{
  const detail = document.getElementById('detail');
  if (!selectedReqId) return;
  const req = reqById[selectedReqId];
  if (!req) return;

  const depCount = (req.data_dependencies || []).length;
  const interaction = req.interaction_id ? intById[req.interaction_id] : null;

  detail.innerHTML = `
    <div id="tab-bar">
      <div class="tab ${{activeTab==='overview'?'active':''}}" data-tab="overview">Overview</div>
      <div class="tab ${{activeTab==='req-headers'?'active':''}}" data-tab="req-headers">Request Headers</div>
      <div class="tab ${{activeTab==='req-body'?'active':''}}" data-tab="req-body">Request Body</div>
      <div class="tab ${{activeTab==='resp-headers'?'active':''}}" data-tab="resp-headers">Response Headers</div>
      <div class="tab ${{activeTab==='resp-body'?'active':''}}" data-tab="resp-body">Response Body</div>
      <div class="tab ${{activeTab==='curl'?'active':''}}" data-tab="curl">cURL</div>
      <div class="tab ${{activeTab==='deps'?'active':''}}" data-tab="deps">Dependencies${{depCount > 0 ? '<span class="badge">'+depCount+'</span>' : ''}}</div>
    </div>
    <div id="tab-content"></div>`;

  detail.querySelectorAll('.tab').forEach(t => {{
    t.addEventListener('click', () => {{ activeTab = t.dataset.tab; renderDetail(); }});
  }});

  const content = detail.querySelector('#tab-content');

  if (activeTab === 'overview') {{
    const depHtml = depCount > 0
      ? `<a style="color:var(--accent);cursor:pointer" onclick="activeTab='deps';renderDetail()">
           ${{depCount}} dependency${{depCount>1?'ies':''}} found
         </a>`
      : '<span class="no-data">None detected</span>';
    const trigHtml = interaction
      ? `<span class="int-type ${{escHtml(interaction.type)}}" style="font-size:9px;padding:1px 5px;border-radius:3px;font-weight:700;text-transform:uppercase">
           ${{escHtml(interaction.type)}}
         </span>
         <span style="margin-left:6px;color:var(--text)">${{escHtml(intLabel(interaction).substring(0,80))}}</span>`
      : '<span class="no-data">–</span>';

    content.innerHTML = `
      <div class="overview-grid">
        <div class="label">URL</div>
        <div class="value url">${{escHtml(req.url)}}</div>
        <div class="label">Method</div>
        <div class="value"><span class="method ${{methodClass(req.method)}}" style="display:inline-block;min-width:0">${{escHtml(req.method)}}</span></div>
        <div class="label">Status</div>
        <div class="value ${{statusClass(req.response_status)}}">${{escHtml(String(req.response_status ?? '–'))}}</div>
        <div class="label">Resource type</div>
        <div class="value">${{escHtml(req.resource_type)}}</div>
        <div class="label">Content-Type (resp)</div>
        <div class="value">${{escHtml(req.response_content_type ?? '–')}}</div>
        <div class="label">Timestamp</div>
        <div class="value">${{escHtml(req.timestamp)}}</div>
        <div class="label">Triggered by</div>
        <div class="value">${{trigHtml}}</div>
        <div class="label">Dependencies</div>
        <div class="value">${{depHtml}}</div>
      </div>`;
    return;
  }}

  if (activeTab === 'req-headers') {{
    content.innerHTML = kvTable(req.request_headers || {{}});
    return;
  }}

  if (activeTab === 'req-body') {{
    if (!req.request_body && !req.request_body_raw) {{
      content.innerHTML = '<p class="no-data">No request body.</p>';
      return;
    }}
    const body = req.request_body ?? req.request_body_raw;
    content.innerHTML = `
      <div class="section-title">Body (${{escHtml(req.request_body_type || 'raw')}})</div>
      <div class="json-wrap">${{typeof body === 'object' ? syntaxJSON(body) : escHtml(String(body))}}</div>`;
    return;
  }}

  if (activeTab === 'resp-headers') {{
    content.innerHTML = kvTable(req.response_headers || {{}});
    return;
  }}

  if (activeTab === 'resp-body') {{
    if (req.response_json !== undefined && req.response_json !== null) {{
      content.innerHTML = `
        <div class="section-title">JSON Response</div>
        <div class="json-wrap">${{syntaxJSON(req.response_json)}}</div>`;
    }} else if (req.response_body_raw) {{
      content.innerHTML = `
        <div class="section-title">Raw body</div>
        <div class="json-wrap">${{escHtml(req.response_body_raw.substring(0, 50000))}}</div>`;
    }} else {{
      content.innerHTML = '<p class="no-data">No response body captured (static asset or failed request).</p>';
    }}
    return;
  }}

  if (activeTab === 'curl') {{
    content.innerHTML = `
      <div class="section-title">Equivalent cURL command</div>
      <div class="curl-wrap">
        <button class="copy-btn" id="copy-curl-btn">Copy</button>
        <div class="curl-code" id="curl-code-block">${{escHtml(req.curl)}}</div>
      </div>
      <p style="margin-top:12px;color:var(--dim);font-size:11px">
        Note: some headers (sec-*, accept-encoding, etc.) are browser-only and have been omitted.
      </p>`;
    document.getElementById('copy-curl-btn').addEventListener('click', function() {{
      navigator.clipboard.writeText(req.curl).then(() => {{
        this.textContent = 'Copied!';
        this.classList.add('copied');
        setTimeout(() => {{ this.textContent = 'Copy'; this.classList.remove('copied'); }}, 2000);
      }});
    }});
    return;
  }}

  if (activeTab === 'deps') {{
    const deps = req.data_dependencies || [];
    if (deps.length === 0) {{
      content.innerHTML = '<p class="no-data">No cross-request data dependencies detected for this request.</p>';
      return;
    }}
    content.innerHTML = `
      <div class="section-title">Data Dependencies — values from earlier responses reused here</div>
      ${{deps.map(dep => `
        <div class="dep-item">
          <div class="dep-used-in">Used in: ${{escHtml(dep.used_in)}}</div>
          <div class="dep-value">${{escHtml(dep.value_preview)}}</div>
          <div class="dep-source">
            Sourced from response of
            <a onclick="selectReq('${{escHtml(dep.source_request_id)}}')">${{escHtml(dep.source_request_id)}}</a>
            at path <span class="dep-src-path">${{escHtml(dep.source_json_path)}}</span>
          </div>
        </div>`).join('')}}`;
    return;
  }}
}}

function kvTable(obj) {{
  if (!obj || Object.keys(obj).length === 0)
    return '<p class="no-data">None.</p>';
  return '<table class="kv-table"><tbody>' +
    Object.entries(obj).map(([k, v]) =>
      `<tr><td>${{escHtml(k)}}</td><td>${{escHtml(String(v))}}</td></tr>`
    ).join('') +
    '</tbody></table>';
}}

// ── Wire controls ─────────────────────────────────────────────────────────────

document.getElementById('url-filter').addEventListener('input', renderSidebar);
document.getElementById('chk-api-only').addEventListener('change', renderSidebar);
document.getElementById('chk-expand-all').addEventListener('change', renderSidebar);

// ── Initial render ────────────────────────────────────────────────────────────

// Auto-expand first interaction
if (SESSION.interactions.length > 0) {{
  SESSION.interactions.slice(0, 3).forEach(i => expandedGroups[i.id] = true);
}}
renderSidebar();
</script>
</body>
</html>"""


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

async def main() -> None:
    parser = argparse.ArgumentParser(
        description='Network Traffic Inspector — Playwright edition',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='End a session: close the browser window or press Ctrl+C.',
    )
    parser.add_argument('url', help='Starting URL to open in the browser')
    parser.add_argument('--output', '-o', default='./sessions',
                        help='Parent directory for session output (default: ./sessions)')
    parser.add_argument('--headless', action='store_true',
                        help='Run browser in headless mode')
    parser.add_argument('--slow-mo', type=int, default=0, metavar='MS',
                        help='Slow-motion delay in milliseconds (default: 0)')
    args = parser.parse_args()

    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    output_dir = Path(args.output) / ts

    inspector = NetworkInspector(output_dir)

    stop = asyncio.Event()

    def _handle_stop() -> None:
        print('\n[Inspector] Stopping session…')
        stop.set()

    loop = asyncio.get_event_loop()
    try:
        loop.add_signal_handler(signal.SIGINT, _handle_stop)
        loop.add_signal_handler(signal.SIGTERM, _handle_stop)
    except (NotImplementedError, RuntimeError):
        pass  # Windows / non-main-thread

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=args.headless,
            slow_mo=args.slow_mo,
        )
        context = await browser.new_context(
            viewport={'width': 1280, 'height': 800},
        )
        page = await context.new_page()
        await inspector.attach(page)

        print('[Inspector] Session started')
        print(f'[Inspector] URL:    {args.url}')
        print(f'[Inspector] Output: {output_dir}')
        print('[Inspector] Close the browser or press Ctrl+C to end the session.\n')

        try:
            await page.goto(args.url, wait_until='domcontentloaded')
        except Exception as exc:
            print(f'[Inspector] Warning: initial navigation error: {exc}')

        page.on('close', lambda: stop.set())
        context.on('close', lambda: stop.set())

        await stop.wait()

        try:
            await browser.close()
        except Exception:
            pass

    inspector.finish()


if __name__ == '__main__':
    asyncio.run(main())
