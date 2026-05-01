"""
Web automation driver built on Playwright.

WebRecorder  – launches a headed browser and captures user interactions as a
               list of JSON-serialisable step dicts.
WebPlayer    – replays a step list, waiting intelligently for elements and
               pausing when an authentication wall is detected.
"""
from __future__ import annotations

import asyncio
import queue
import threading
from typing import Callable

# ── JavaScript injected into every page/frame during recording ────────────────
_RECORDER_JS = r"""
(function () {
  if (window.__recorderInstalled__) return;
  window.__recorderInstalled__ = true;

  // Walk up the DOM to find the most meaningful clickable ancestor.
  function meaningfulTarget(el) {
    const clickableTags = new Set(['a', 'button', 'input', 'select', 'textarea', 'label', 'summary']);
    const clickableRoles = new Set(['button','link','checkbox','radio','menuitem','tab','option','switch']);
    let cur = el;
    while (cur && cur !== document.body) {
      const tag = cur.tagName.toLowerCase();
      if (clickableTags.has(tag)) return cur;
      const role = (cur.getAttribute('role') || '').toLowerCase();
      if (clickableRoles.has(role)) return cur;
      if (cur.getAttribute('onclick')) return cur;
      cur = cur.parentElement;
    }
    return el;
  }

  function escapeCSS(id) {
    return id.replace(/([\!\"\#\$\%\&\'\(\)\*\+\,\.\/:;\<\=\>\?\@\[\\\]\^\`\{\|\}\~\s])/g, '\\$1');
  }

  function getCSSPath(el) {
    const parts = [];
    let cur = el;
    while (cur && cur !== document.body) {
      if (cur.id) {
        parts.unshift('#' + escapeCSS(cur.id));
        break;
      }
      const tag = cur.tagName.toLowerCase();
      const siblings = cur.parentElement
        ? Array.from(cur.parentElement.children).filter(c => c.tagName === cur.tagName)
        : [];
      const part = siblings.length > 1
        ? tag + ':nth-of-type(' + (siblings.indexOf(cur) + 1) + ')'
        : tag;
      parts.unshift(part);
      cur = cur.parentElement;
    }
    return parts.join(' > ');
  }

  function getXPath(el) {
    const parts = [];
    let cur = el;
    while (cur && cur.nodeType === Node.ELEMENT_NODE) {
      const tag = cur.tagName.toLowerCase();
      const siblings = cur.parentNode
        ? Array.from(cur.parentNode.childNodes).filter(n => n.tagName === cur.tagName)
        : [];
      parts.unshift(siblings.length > 1 ? tag + '[' + (siblings.indexOf(cur) + 1) + ']' : tag);
      cur = cur.parentNode;
    }
    return '/' + parts.join('/');
  }

  function buildSelectors(el) {
    const list = [];
    if (el.id)
      list.push({ type: 'css', value: '#' + escapeCSS(el.id) });
    if (el.getAttribute('data-testid'))
      list.push({ type: 'css', value: '[data-testid="' + el.getAttribute('data-testid') + '"]' });
    if (el.getAttribute('aria-label'))
      list.push({ type: 'aria_label', value: el.getAttribute('aria-label') });
    if (el.getAttribute('name'))
      list.push({ type: 'css', value: el.tagName.toLowerCase() + '[name="' + el.getAttribute('name') + '"]' });
    const txt = el.textContent.trim().slice(0, 80);
    if (txt && ['BUTTON','A','LABEL','SUMMARY'].includes(el.tagName))
      list.push({ type: 'text', value: txt });
    list.push({ type: 'xpath', value: getXPath(el) });
    list.push({ type: 'css',   value: getCSSPath(el) });
    // deduplicate
    const seen = new Set();
    return list.filter(s => { const k = s.type + ':' + s.value; return seen.has(k) ? false : (seen.add(k), true); });
  }

  function elInfo(el) {
    return {
      tag:         el.tagName.toLowerCase(),
      id:          el.id || null,
      name:        el.getAttribute('name') || null,
      aria_label:  el.getAttribute('aria-label') || null,
      role:        el.getAttribute('role') || null,
      type_attr:   el.getAttribute('type') || null,
      placeholder: el.getAttribute('placeholder') || null,
      text:        el.textContent.trim().slice(0, 100) || null,
      href:        el.href || null,
    };
  }

  // ── Click capture ────────────────────────────────────────────────
  document.addEventListener('click', function (e) {
    const el = meaningfulTarget(e.target);
    const tag = el.tagName.toLowerCase();
    const typeAttr = (el.getAttribute('type') || '').toLowerCase();
    // inputs that produce fill/select events are captured there instead
    if (['input', 'textarea'].includes(tag) && !['checkbox', 'radio', 'button', 'submit', 'reset'].includes(typeAttr))
      return;
    if (tag === 'select') return;
    const selectors = buildSelectors(el);
    window.__recordWebAction__({
      type: 'click',
      primary_selector: selectors[0],
      fallback_selectors: selectors.slice(1),
      element_info: elInfo(el),
    });
  }, true);

  // ── Text input capture (debounced) ───────────────────────────────
  const inputTimers = new WeakMap();
  document.addEventListener('input', function (e) {
    const el = e.target;
    if (el.tagName === 'SELECT') return;
    if (inputTimers.has(el)) clearTimeout(inputTimers.get(el));
    inputTimers.set(el, setTimeout(function () {
      const selectors = buildSelectors(el);
      window.__recordWebAction__({
        type: 'fill',
        primary_selector: selectors[0],
        fallback_selectors: selectors.slice(1),
        element_info: elInfo(el),
        value: el.value,
      });
    }, 700));
  }, true);

  // ── Select/dropdown capture ──────────────────────────────────────
  document.addEventListener('change', function (e) {
    const el = e.target;
    if (el.tagName !== 'SELECT') return;
    const selectors = buildSelectors(el);
    window.__recordWebAction__({
      type: 'select_option',
      primary_selector: selectors[0],
      fallback_selectors: selectors.slice(1),
      element_info: elInfo(el),
      value: el.value,
      option_text: el.options[el.selectedIndex] ? el.options[el.selectedIndex].text : el.value,
    });
  }, true);

  // ── Special key capture ──────────────────────────────────────────
  const SPECIAL = new Set(['Enter','Tab','Escape','F1','F2','F3','F4','F5',
                           'F6','F7','F8','F9','F10','F11','F12']);
  document.addEventListener('keydown', function (e) {
    if (!SPECIAL.has(e.key)) return;
    window.__recordWebAction__({ type: 'key_press', key: e.key });
  }, true);

})();
"""

# ── Selector resolution helpers ───────────────────────────────────────────────

async def _resolve_locator(page, selector: dict):
    """Return a Playwright Locator for a selector dict."""
    t = selector.get("type", "css")
    v = selector.get("value", "")
    if t == "css":
        return page.locator(v)
    if t == "aria_label":
        return page.get_by_label(v)
    if t == "text":
        return page.get_by_text(v, exact=False)
    if t == "xpath":
        return page.locator(f"xpath={v}")
    return page.locator(v)


async def _find_element(page, step: dict, timeout_ms: int = 10_000):
    """
    Try the primary selector then each fallback.
    Raises RuntimeError with full diagnostic detail if nothing is found.
    """
    selectors = [step["primary_selector"]] + step.get("fallback_selectors", [])
    errors = []
    for sel in selectors:
        try:
            loc = await _resolve_locator(page, sel)
            await loc.wait_for(state="visible", timeout=timeout_ms)
            return loc
        except Exception as exc:
            errors.append(f"  [{sel.get('type')}] {sel.get('value')!r} → {exc}")

    el_info = step.get("element_info", {})
    raise RuntimeError(
        f"Element not found for step: {step.get('description', step.get('type'))}\n"
        f"Element metadata: {el_info}\n"
        f"Tried {len(selectors)} selector(s):\n" + "\n".join(errors)
    )


# ── Auth-wall detection ───────────────────────────────────────────────────────

_AUTH_URL_FRAGMENTS = ("/login", "/signin", "/sign-in", "/auth/", "/sso", "/account/login")


async def _is_auth_wall(page) -> bool:
    try:
        if await page.locator("input[type='password']").count() > 0:
            return True
        url = page.url.lower()
        return any(f in url for f in _AUTH_URL_FRAGMENTS)
    except Exception:
        return False


async def _wait_for_auth_complete(page, continue_event: threading.Event, status_cb: Callable):
    """Block until password field disappears OR the user clicks Continue."""
    status_cb("⏸ Authentication required — log in then click Continue in the panel.")
    loop = asyncio.get_event_loop()

    def _check_continue():
        return continue_event.is_set()

    while True:
        if continue_event.is_set():
            continue_event.clear()
            return
        try:
            if await page.locator("input[type='password']").count() == 0:
                return
        except Exception:
            return
        await asyncio.sleep(0.5)


# ═════════════════════════════════════════════════════════════════════════════
# WebRecorder
# ═════════════════════════════════════════════════════════════════════════════

class WebRecorder:
    """
    Launches a headed Chromium browser.  User interactions are captured via
    injected JavaScript and queued for the GUI to consume.

    Usage:
        recorder = WebRecorder(step_queue)
        recorder.start("https://example.com")
        # … user interacts …
        steps = recorder.stop()
    """

    def __init__(self, step_queue: queue.Queue, status_cb: Callable[[str], None]):
        self._q = step_queue
        self._status = status_cb
        self._steps: list[dict] = []
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._browser = None

    # ── Public API ────────────────────────────────────────────────────────────

    def start(self, start_url: str = "about:blank"):
        self._stop_evt.clear()
        self._steps = []
        self._thread = threading.Thread(target=self._run, args=(start_url,), daemon=True)
        self._thread.start()

    def stop(self) -> list[dict]:
        self._stop_evt.set()
        if self._loop and self._browser:
            asyncio.run_coroutine_threadsafe(self._close_browser(), self._loop)
        if self._thread:
            self._thread.join(timeout=8)
        return list(self._steps)

    # ── Thread entry point ────────────────────────────────────────────────────

    def _run(self, start_url: str):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._record(start_url))
        finally:
            self._loop.close()

    async def _close_browser(self):
        try:
            if self._browser and self._browser.is_connected():
                await self._browser.close()
        except Exception:
            pass

    # ── Core recording coroutine ──────────────────────────────────────────────

    async def _record(self, start_url: str):
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            self._browser = await pw.chromium.launch(headless=False)
            context = await self._browser.new_context()

            # expose_function on the context covers all current & future pages
            await context.expose_function("__recordWebAction__", self._on_action)
            await context.add_init_script(_RECORDER_JS)

            page = await context.new_page()
            page.on("framenavigated", lambda frame: self._on_navigate(page, frame))
            context.on("page", lambda p: self._on_new_page(p))

            if start_url and start_url not in ("about:blank", ""):
                nav_step = {"type": "navigate", "url": start_url,
                            "description": f"Navigate to {start_url}"}
                self._steps.append(nav_step)
                self._q.put(("step", nav_step))
                await page.goto(start_url)

            self._status("Recording — interact with the browser. Press F12 or Stop to finish.")

            while not self._stop_evt.is_set():
                try:
                    await asyncio.sleep(0.25)
                    if not self._browser.is_connected():
                        break
                except Exception:
                    break

            await self._close_browser()
        self._status("Recording stopped.")
        self._q.put(("done", None))

    # ── Callbacks (called from asyncio loop via expose_function) ──────────────

    def _on_action(self, action: dict):
        action["description"] = self._describe(action)

        # Merge consecutive fill steps on the same selector instead of appending
        if action["type"] == "fill":
            key = _sel_key(action.get("primary_selector"))
            for i in range(len(self._steps) - 1, max(len(self._steps) - 6, -1), -1):
                s = self._steps[i]
                if s.get("type") == "fill" and _sel_key(s.get("primary_selector")) == key:
                    self._steps[i]["value"] = action["value"]
                    self._q.put(("update_step", (i, self._steps[i])))
                    return

        self._steps.append(action)
        self._q.put(("step", action))

    def _on_navigate(self, page, frame):
        if frame != page.main_frame:
            return
        url = frame.url
        if url in ("about:blank", "chrome-error://chromewebdata/"):
            return
        if self._steps and self._steps[-1].get("type") == "navigate" \
                and self._steps[-1].get("url") == url:
            return
        step = {"type": "navigate", "url": url, "description": f"Navigate to {url}"}
        self._steps.append(step)
        self._q.put(("step", step))

    def _on_new_page(self, page):
        page.on("framenavigated", lambda frame: self._on_navigate(page, frame))

    @staticmethod
    def _describe(action: dict) -> str:
        t = action.get("type", "")
        el = action.get("element_info", {})
        label = (el.get("aria_label") or el.get("name") or el.get("placeholder")
                 or (el.get("text") or "")[:40]
                 or (action.get("primary_selector") or {}).get("value", ""))
        if t == "click":       return f"Click {el.get('tag','element')}: {label!r}"
        if t == "fill":        return f"Fill {label!r}"
        if t == "select_option": return f"Select {action.get('option_text','')!r} in {label!r}"
        if t == "key_press":   return f"Press {action.get('key')}"
        if t == "navigate":    return f"Navigate to {action.get('url')}"
        return t


def _sel_key(sel: dict | None) -> str:
    if not sel:
        return ""
    return f"{sel.get('type')}:{sel.get('value')}"


# ═════════════════════════════════════════════════════════════════════════════
# WebPlayer
# ═════════════════════════════════════════════════════════════════════════════

class WebPlayer:
    """
    Replays a recorded step list in a headed browser.

    Callbacks (all called from the player thread — schedule GUI updates via
    root.after if needed):
        status_cb(msg)   – progress message
        error_cb(msg)    – fatal error detail; playback stops
        complete_cb()    – all steps finished successfully
    """

    def __init__(
        self,
        status_cb: Callable[[str], None],
        error_cb: Callable[[str], None],
        complete_cb: Callable[[], None],
    ):
        self._status = status_cb
        self._error = error_cb
        self._complete = complete_cb
        self._continue_auth = threading.Event()
        self._abort = threading.Event()

    def play(self, steps: list[dict], variables: dict):
        self._abort.clear()
        self._continue_auth.clear()
        t = threading.Thread(target=self._run, args=(steps, variables), daemon=True)
        t.start()

    def signal_auth_continue(self):
        """Called by the GUI Continue button."""
        self._continue_auth.set()

    def abort(self):
        self._abort.set()

    # ── Thread entry ──────────────────────────────────────────────────────────

    def _run(self, steps, variables):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._play(steps, variables))
        finally:
            loop.close()

    # ── Core playback coroutine ───────────────────────────────────────────────

    async def _play(self, steps: list[dict], variables: dict):
        from playwright.async_api import async_playwright
        import variable_manager as vm

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=False)
            page = await browser.new_page()

            try:
                for idx, raw_step in enumerate(steps):
                    if self._abort.is_set():
                        self._status("Playback aborted.")
                        return

                    step = vm.substitute_step(raw_step, variables)
                    self._status(
                        f"Step {idx + 1}/{len(steps)}: {step.get('description', step.get('type'))}"
                    )

                    # Auth-wall check before each step
                    if await _is_auth_wall(page):
                        await _wait_for_auth_complete(page, self._continue_auth, self._status)

                    try:
                        await self._execute(page, step)
                    except Exception as exc:
                        self._error(self._format_error(step, idx, exc))
                        return

                self._status("✓ Playback complete.")
                self._complete()
            finally:
                await browser.close()

    async def _execute(self, page, step: dict):
        t = step["type"]

        if t == "navigate":
            await page.goto(step["url"])
            await self._smart_wait(page)

        elif t == "click":
            loc = await _find_element(page, step)
            prev_url = page.url
            await loc.click()
            # If the click triggered a navigation, wait for it to settle
            await asyncio.sleep(0.15)
            if page.url != prev_url:
                await self._smart_wait(page)

        elif t == "fill":
            loc = await _find_element(page, step)
            await loc.fill(step.get("value", ""))

        elif t == "select_option":
            loc = await _find_element(page, step)
            await loc.select_option(value=step.get("value", ""))

        elif t == "key_press":
            await page.keyboard.press(step["key"])
            await asyncio.sleep(0.1)

        elif t == "wait_for_selector":
            await page.wait_for_selector(step["selector"], state="visible",
                                         timeout=step.get("timeout_ms", 15_000))

    async def _smart_wait(self, page):
        """Wait until the page is sufficiently idle to proceed."""
        try:
            await page.wait_for_load_state("networkidle", timeout=8_000)
        except Exception:
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=5_000)
            except Exception:
                await asyncio.sleep(0.5)

    @staticmethod
    def _format_error(step: dict, idx: int, exc: Exception) -> str:
        import json
        lines = [
            f"Playback failed at step {idx + 1}: {step.get('description', step.get('type'))}",
            "",
            f"Error: {exc}",
            "",
            "Step detail:",
            json.dumps(step, indent=2, default=str),
        ]
        return "\n".join(lines)
