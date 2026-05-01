"""
Export recorded actions and sequences as self-contained Python scripts.

Each exported script:
  - imports only stdlib + playwright (or pywinauto for desktop)
  - exposes a run(variables: dict) coroutine / function
  - can be executed directly from the command line
  - accepts variables as  key=value  CLI arguments
"""
from __future__ import annotations

import json
import textwrap
from datetime import datetime


# ═════════════════════════════════════════════════════════════════════════════
# Web action export
# ═════════════════════════════════════════════════════════════════════════════

def export_web_action(action_data: dict, action_name: str, source_key: str) -> str:
    var_defs = action_data.get("variables", [])
    steps    = action_data.get("steps", [])

    var_doc = "\n".join(
        f"        {v['name']}: {v.get('description', '')} (default: {v.get('default', '')!r})"
        for v in var_defs
    ) or "        (none)"

    step_lines = _render_web_steps(steps)
    step_code  = textwrap.indent("\n".join(step_lines), "        ")

    defaults_dict = "{" + ", ".join(
        f"{v['name']!r}: {v.get('default', '')!r}" for v in var_defs
    ) + "}"

    return f'''\
#!/usr/bin/env python3
"""
Auto-generated Playwright automation script
Action : {action_name}
Source : {source_key}
Created: {datetime.now().strftime("%Y-%m-%d %H:%M")}
"""
import asyncio
import re
from playwright.async_api import async_playwright, Page


# ── Variable defaults (override at call-time) ─────────────────────────────────
DEFAULTS: dict[str, str] = {defaults_dict}


def _sub(value: str, variables: dict) -> str:
    return re.sub(r"\\{{{{([^}}]+)\\}}}}", lambda m: str(variables.get(m.group(1).strip(), m.group(0))), value)


async def _find(page: Page, primary: dict, fallbacks: list, timeout_ms: int = 10_000):
    """Try primary selector, then fallbacks; raise with full detail on failure."""
    selectors = [primary] + (fallbacks or [])
    errors = []
    for sel in selectors:
        t, v = sel.get("type", "css"), sel.get("value", "")
        try:
            if t == "css":         loc = page.locator(v)
            elif t == "aria_label": loc = page.get_by_label(v)
            elif t == "text":      loc = page.get_by_text(v, exact=False)
            elif t == "xpath":     loc = page.locator(f"xpath={{v}}")
            else:                  loc = page.locator(v)
            await loc.wait_for(state="visible", timeout=timeout_ms)
            return loc
        except Exception as exc:
            errors.append(f"  [{t}] {{v!r}} → {{exc}}")
    raise RuntimeError(
        "Element not found.\\n" + "\\n".join(errors)
    )


async def _smart_wait(page: Page):
    try:
        await page.wait_for_load_state("networkidle", timeout=8_000)
    except Exception:
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=5_000)
        except Exception:
            import asyncio as _a; await _a.sleep(0.5)


async def run(variables: dict | None = None) -> None:
    """
    Run the "{action_name}" automation.

    Variables:
{var_doc}
    """
    v = {{**DEFAULTS, **(variables or {{}})}}
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=False)
        page    = await browser.new_page()
        try:
{step_code}
        finally:
            await browser.close()


if __name__ == "__main__":
    import sys
    cli_vars = dict(arg.split("=", 1) for arg in sys.argv[1:] if "=" in arg)
    asyncio.run(run(cli_vars))
'''


def _render_web_steps(steps: list[dict]) -> list[str]:
    lines: list[str] = []
    for step in steps:
        t = step.get("type")
        desc = step.get("description", t)

        if t == "navigate":
            url = step["url"]
            lines.append(f"# {desc}")
            lines.append(f"await page.goto(_sub({url!r}, v))")
            lines.append("await _smart_wait(page)")
            lines.append("")

        elif t == "click":
            ps = json.dumps(step["primary_selector"])
            fb = json.dumps(step.get("fallback_selectors", []))
            lines.append(f"# {desc}")
            lines.append(f"_loc = await _find(page, {ps}, {fb})")
            lines.append("_prev_url = page.url")
            lines.append("await _loc.click()")
            lines.append("import asyncio as _a; await _a.sleep(0.15)")
            lines.append("if page.url != _prev_url:")
            lines.append("    await _smart_wait(page)")
            lines.append("")

        elif t == "fill":
            ps  = json.dumps(step["primary_selector"])
            fb  = json.dumps(step.get("fallback_selectors", []))
            val = step.get("value", "")
            lines.append(f"# {desc}")
            lines.append(f"_loc = await _find(page, {ps}, {fb})")
            lines.append(f"await _loc.fill(_sub({val!r}, v))")
            lines.append("")

        elif t == "select_option":
            ps  = json.dumps(step["primary_selector"])
            fb  = json.dumps(step.get("fallback_selectors", []))
            val = step.get("value", "")
            lines.append(f"# {desc}")
            lines.append(f"_loc = await _find(page, {ps}, {fb})")
            lines.append(f"await _loc.select_option(value=_sub({val!r}, v))")
            lines.append("")

        elif t == "key_press":
            key = step.get("key", "")
            lines.append(f"# {desc}")
            lines.append(f"await page.keyboard.press({key!r})")
            lines.append("")

        elif t == "wait_for_selector":
            sel = step.get("selector", "")
            tms = step.get("timeout_ms", 15_000)
            lines.append(f"# {desc}")
            lines.append(f"await page.wait_for_selector({sel!r}, state='visible', timeout={tms})")
            lines.append("")

    return lines if lines else ["pass"]


# ═════════════════════════════════════════════════════════════════════════════
# Desktop action export
# ═════════════════════════════════════════════════════════════════════════════

def export_desktop_action(action_data: dict, action_name: str, source_key: str) -> str:
    var_defs = action_data.get("variables", [])
    steps    = action_data.get("steps", [])

    var_doc = "\n".join(
        f"        {v['name']}: {v.get('description', '')} (default: {v.get('default', '')!r})"
        for v in var_defs
    ) or "        (none)"

    step_lines = _render_desktop_steps(steps)
    step_code  = textwrap.indent("\n".join(step_lines), "    ")

    defaults_dict = "{" + ", ".join(
        f"{v['name']!r}: {v.get('default', '')!r}" for v in var_defs
    ) + "}"

    return f'''\
#!/usr/bin/env python3
"""
Auto-generated pywinauto desktop automation script
Action : {action_name}
Source : {source_key}
Created: {datetime.now().strftime("%Y-%m-%d %H:%M")}

Requires: pywinauto  (pip install pywinauto)
Platform: Windows only
"""
import re
import time
from pywinauto import Application, Desktop


DEFAULTS: dict[str, str] = {defaults_dict}


def _sub(value: str, variables: dict) -> str:
    return re.sub(r"\\{{{{([^}}]+)\\}}}}", lambda m: str(variables.get(m.group(1).strip(), m.group(0))), value)


def _find_ctrl(win, control_name=None, auto_id=None, control_type=None):
    criteria = {{k: v for k, v in
                 dict(name=control_name, auto_id=auto_id, control_type=control_type).items()
                 if v}}
    try:
        return win.child_window(**criteria).wrapper_object()
    except Exception as exc:
        raise RuntimeError(f"Control not found: {{criteria}}\\n{{exc}}")


def run(variables: dict | None = None) -> None:
    """
    Run the "{action_name}" automation.

    Variables:
{var_doc}
    """
    v = {{**DEFAULTS, **(variables or {{}})}}
    app = None
{step_code}


if __name__ == "__main__":
    import sys
    cli_vars = dict(arg.split("=", 1) for arg in sys.argv[1:] if "=" in arg)
    run(cli_vars)
'''


def _render_desktop_steps(steps: list[dict]) -> list[str]:
    lines: list[str] = []
    win_var_map: dict[str, str] = {}  # window_title → variable name
    win_counter = 0

    for step in steps:
        t    = step.get("type")
        desc = step.get("description", t)
        wtitle = step.get("window_title", "")

        if t == "launch":
            exe = step.get("exe_path", "")
            lines.append(f"# {desc}")
            lines.append(f"app = Application(backend='uia').start(_sub({exe!r}, v))")
            lines.append("time.sleep(1.5)")
            lines.append("")

        elif t in ("click", "type_keys"):
            if wtitle not in win_var_map:
                win_counter += 1
                win_var_map[wtitle] = f"_win{win_counter}"
            wvar = win_var_map[wtitle]
            ctrl_name = step.get("control_name") or None
            auto_id   = step.get("auto_id") or None
            ctrl_type = step.get("control_type") or None

            lines.append(f"# {desc}")
            lines.append(
                f"{wvar} = Desktop(backend='uia').window(title_re=r'.*{wtitle}.*')"
            )
            if t == "click":
                lines.append(
                    f"_find_ctrl({wvar}, {ctrl_name!r}, {auto_id!r}, {ctrl_type!r}).click_input()"
                )
            else:
                val = step.get("value", "")
                lines.append(
                    f"_ctrl = _find_ctrl({wvar}, {ctrl_name!r}, {auto_id!r}, {ctrl_type!r})"
                )
                lines.append("_ctrl.set_focus()")
                lines.append(f"_ctrl.type_keys(_sub({val!r}, v), with_spaces=True)")
            lines.append("time.sleep(0.2)")
            lines.append("")

        elif t == "key_press":
            key = step.get("key", "")
            lines.append(f"# {desc}")
            lines.append(f"from pywinauto.keyboard import send_keys")
            lines.append(f"send_keys('{{{{ {key} }}}}')")
            lines.append("")

    return lines if lines else ["pass"]


# ═════════════════════════════════════════════════════════════════════════════
# Sequence export
# ═════════════════════════════════════════════════════════════════════════════

def export_sequence(seq_data: dict, store: dict, seq_name: str) -> str:
    """
    Generate a script that imports and calls each action function in order.
    Each action becomes a separate function defined inline.
    """
    import action_store as ast

    func_blocks: list[str] = []
    call_lines:  list[str] = []
    imports_needed = {"web": False, "desktop": False}

    for idx, seq_step in enumerate(seq_data.get("steps", [])):
        src_key  = seq_step["source"]
        act_name = seq_step["action"]
        action   = ast.get_action(store, src_key, act_name)
        source   = ast.get_source(store, src_key)
        if not action or not source:
            continue

        drv       = source.get("type", "web")
        func_name = f"_step_{idx + 1}_{act_name.lower().replace(' ', '_')}"
        imports_needed[drv] = True

        if drv == "web":
            inner = _render_web_steps(action.get("steps", []))
            inner_code = textwrap.indent("\n".join(inner), "    ")
            func_blocks.append(
                f"async def {func_name}(page, v: dict):\n"
                f"    # {act_name} on {src_key}\n"
                f"{inner_code}\n"
            )
            call_lines.append(f"    await {func_name}(page, all_vars)")
        else:
            inner = _render_desktop_steps(action.get("steps", []))
            inner_code = textwrap.indent("\n".join(inner), "    ")
            func_blocks.append(
                f"def {func_name}(v: dict):\n"
                f"    # {act_name} on {src_key}\n"
                f"{inner_code}\n"
            )
            call_lines.append(f"    {func_name}(all_vars)")

    web_imports = (
        "import asyncio\n"
        "import re\n"
        "from playwright.async_api import async_playwright, Page\n"
    ) if imports_needed["web"] else ""

    desktop_imports = (
        "import time\n"
        "from pywinauto import Application, Desktop\n"
    ) if imports_needed["desktop"] else ""

    run_body = "\n".join(call_lines) or "    pass"

    return f'''\
#!/usr/bin/env python3
"""
Auto-generated sequence script
Sequence: {seq_name}
Created : {datetime.now().strftime("%Y-%m-%d %H:%M")}
"""
{web_imports}{desktop_imports}
# ── Shared helpers ────────────────────────────────────────────────────────────

def _sub(value: str, variables: dict) -> str:
    import re as _re
    return _re.sub(r"\\{{{{([^}}]+)\\}}}}", lambda m: str(variables.get(m.group(1).strip(), m.group(0))), value)

{"".join(func_blocks)}

# ── Sequence entry point ──────────────────────────────────────────────────────

def run(variables: dict | None = None) -> None:
    """Run the full "{seq_name}" sequence."""
    all_vars = variables or {{}}
    {"async " if imports_needed["web"] else ""}def _main():
{textwrap.indent(run_body, "        ")}
    {"asyncio.run(_main())" if imports_needed["web"] else "_main()"}


if __name__ == "__main__":
    import sys
    cli_vars = dict(arg.split("=", 1) for arg in sys.argv[1:] if "=" in arg)
    run(cli_vars)
'''
