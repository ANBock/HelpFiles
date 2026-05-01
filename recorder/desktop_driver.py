"""
Desktop automation driver (Windows only).

Uses pywinauto to identify controls and pynput to capture global mouse/keyboard
events during recording.  On non-Windows platforms all classes degrade to stubs
that raise RuntimeError if actually invoked.
"""
from __future__ import annotations

import platform
import queue
import threading
import time
from typing import Callable

WINDOWS = platform.system() == "Windows"

# ── Optional imports ──────────────────────────────────────────────────────────

if WINDOWS:
    try:
        from pywinauto import Desktop as _PwaDesktop
        from pywinauto import Application as _PwaApp
        _PWA_OK = True
    except ImportError:
        _PWA_OK = False

    try:
        from pynput import mouse as _pmouse, keyboard as _pkeyboard
        _PYNPUT_OK = True
    except ImportError:
        _PYNPUT_OK = False
else:
    _PWA_OK = False
    _PYNPUT_OK = False


# ── Control introspection ─────────────────────────────────────────────────────

def _ctrl_info_at(x: int, y: int) -> dict | None:
    """Return pywinauto element info for the control under (x, y)."""
    if not _PWA_OK:
        return None
    try:
        desktop = _PwaDesktop(backend="uia")
        ctrl = desktop.from_point(x, y)
        ei = ctrl.element_info
        top = ctrl.top_level_parent()
        return {
            "window_title":  top.element_info.name,
            "window_class":  top.element_info.class_name,
            "control_type":  ei.control_type,
            "control_name":  ei.name,
            "auto_id":       ei.automation_id or "",
            "class_name":    ei.class_name,
            "x": x, "y": y,
        }
    except Exception:
        return None


def _describe_desktop_step(action: dict) -> str:
    t = action.get("type", "")
    name = action.get("control_name") or action.get("window_title") or ""
    if t == "click":      return f"Click desktop control: {name!r}"
    if t == "type_keys":  return f"Type into {name!r}"
    if t == "key_press":  return f"Press {action.get('key')}"
    if t == "launch":     return f"Launch {action.get('exe_path')}"
    return t


# ═════════════════════════════════════════════════════════════════════════════
# DesktopRecorder
# ═════════════════════════════════════════════════════════════════════════════

class DesktopRecorder:
    """
    Records mouse clicks and keyboard input on Windows desktop applications.

    Requires:  pywinauto, pynput
    Falls back gracefully (raises RuntimeError) on non-Windows.
    """

    def __init__(self, step_queue: queue.Queue, status_cb: Callable[[str], None]):
        self._q = step_queue
        self._status = status_cb
        self._steps: list[dict] = []
        self._stop_evt = threading.Event()
        self._mouse_listener = None
        self._kb_listener = None
        self._pending_type: dict | None = None   # accumulate key strokes per control
        self._pending_ctrl: tuple | None = None  # (window_title, control_name)

    # ── Public API ────────────────────────────────────────────────────────────

    def start(self, exe_path: str = ""):
        if not WINDOWS:
            raise RuntimeError("Desktop recording is only supported on Windows.")
        if not _PWA_OK:
            raise RuntimeError("pywinauto is not installed.  Run: pip install pywinauto")
        if not _PYNPUT_OK:
            raise RuntimeError("pynput is not installed.  Run: pip install pynput")

        self._stop_evt.clear()
        self._steps = []
        self._pending_type = None
        self._pending_ctrl = None

        if exe_path:
            launch_step = {
                "type": "launch",
                "exe_path": exe_path,
                "description": f"Launch {exe_path}",
            }
            self._steps.append(launch_step)
            self._q.put(("step", launch_step))

        self._mouse_listener = _pmouse.Listener(on_click=self._on_click)
        self._kb_listener = _pkeyboard.Listener(
            on_press=self._on_key_press,
            on_release=self._on_key_release,
        )
        self._mouse_listener.start()
        self._kb_listener.start()
        self._status("Recording desktop — click controls and type. Press F12 or Stop to finish.")

    def stop(self) -> list[dict]:
        self._stop_evt.set()
        self._flush_pending_type()
        if self._mouse_listener:
            self._mouse_listener.stop()
        if self._kb_listener:
            self._kb_listener.stop()
        self._status("Recording stopped.")
        self._q.put(("done", None))
        return list(self._steps)

    # ── Input callbacks ───────────────────────────────────────────────────────

    def _on_click(self, x, y, button, pressed):
        if not pressed or self._stop_evt.is_set():
            return
        if button != _pmouse.Button.left:
            return

        info = _ctrl_info_at(x, y)
        if not info:
            return

        ctrl_key = (info["window_title"], info["control_name"])

        # Flush any pending type buffer if clicking a different control
        if self._pending_ctrl and self._pending_ctrl != ctrl_key:
            self._flush_pending_type()

        step = {
            "type": "click",
            **info,
            "description": _describe_desktop_step({"type": "click", **info}),
        }
        self._steps.append(step)
        self._q.put(("step", step))

    # Accumulate printable characters into a type_keys step
    _PRINTABLE = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
                     "0123456789 !@#$%^&*()-_=+[]{}|;:',.<>?/`~\"\\")

    def _on_key_press(self, key):
        if self._stop_evt.is_set():
            return

        # Stop on F12
        try:
            if key == _pkeyboard.Key.f12:
                self.stop()
                return
        except AttributeError:
            pass

        # Collect printable characters
        try:
            char = key.char
            if char and char in self._PRINTABLE:
                # Determine which control is focused
                info = self._focused_ctrl_info()
                if info:
                    ctrl_key = (info["window_title"], info["control_name"])
                    if self._pending_ctrl != ctrl_key:
                        self._flush_pending_type()
                        self._pending_ctrl = ctrl_key
                        self._pending_type = {"ctrl_info": info, "chars": ""}
                    if self._pending_type:
                        self._pending_type["chars"] += char
                return
        except AttributeError:
            pass

        # Special keys
        special_map = {
            _pkeyboard.Key.enter:  "Enter",
            _pkeyboard.Key.tab:    "Tab",
            _pkeyboard.Key.esc:    "Escape",
            _pkeyboard.Key.backspace: "BackSpace",
            _pkeyboard.Key.delete: "Delete",
            _pkeyboard.Key.home:   "Home",
            _pkeyboard.Key.end:    "End",
        }
        try:
            name = special_map.get(key)
            if name:
                self._flush_pending_type()
                step = {"type": "key_press", "key": name,
                        "description": f"Press {name}"}
                self._steps.append(step)
                self._q.put(("step", step))
        except Exception:
            pass

    def _on_key_release(self, key):
        pass

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _flush_pending_type(self):
        if self._pending_type and self._pending_type.get("chars"):
            info = self._pending_type["ctrl_info"]
            step = {
                "type": "type_keys",
                **info,
                "value": self._pending_type["chars"],
                "description": _describe_desktop_step(
                    {"type": "type_keys", **info}
                ) + f" → {self._pending_type['chars']!r}",
            }
            self._steps.append(step)
            self._q.put(("step", step))
        self._pending_type = None
        self._pending_ctrl = None

    @staticmethod
    def _focused_ctrl_info() -> dict | None:
        if not _PWA_OK:
            return None
        try:
            desktop = _PwaDesktop(backend="uia")
            focused = desktop.get_focus()
            ei = focused.element_info
            top = focused.top_level_parent()
            return {
                "window_title":  top.element_info.name,
                "window_class":  top.element_info.class_name,
                "control_type":  ei.control_type,
                "control_name":  ei.name,
                "auto_id":       ei.automation_id or "",
                "class_name":    ei.class_name,
            }
        except Exception:
            return None


# ═════════════════════════════════════════════════════════════════════════════
# DesktopPlayer
# ═════════════════════════════════════════════════════════════════════════════

class DesktopPlayer:
    """
    Replays recorded desktop steps via pywinauto.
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
        self._abort = threading.Event()
        self._app: "_PwaApp | None" = None

    def play(self, steps: list[dict], variables: dict):
        if not WINDOWS:
            self._error("Desktop playback is only supported on Windows.")
            return
        if not _PWA_OK:
            self._error("pywinauto is not installed.  Run: pip install pywinauto")
            return
        self._abort.clear()
        t = threading.Thread(target=self._run, args=(steps, variables), daemon=True)
        t.start()

    def abort(self):
        self._abort.set()

    # ── Thread entry ──────────────────────────────────────────────────────────

    def _run(self, steps: list[dict], variables: dict):
        import variable_manager as vm
        for idx, raw_step in enumerate(steps):
            if self._abort.is_set():
                self._status("Playback aborted.")
                return
            step = vm.substitute_step(raw_step, variables)
            self._status(
                f"Step {idx + 1}/{len(steps)}: {step.get('description', step.get('type'))}"
            )
            try:
                self._execute(step)
            except Exception as exc:
                self._error(self._format_error(step, idx, exc))
                return
        self._status("✓ Playback complete.")
        self._complete()

    def _execute(self, step: dict):
        t = step["type"]

        if t == "launch":
            self._app = _PwaApp(backend="uia").start(step["exe_path"])
            time.sleep(1.5)

        elif t == "click":
            ctrl = self._find_control(step)
            ctrl.click_input()
            time.sleep(0.2)

        elif t == "type_keys":
            ctrl = self._find_control(step)
            ctrl.set_focus()
            ctrl.type_keys(step.get("value", ""), with_spaces=True)

        elif t == "key_press":
            from pywinauto.keyboard import send_keys
            send_keys("{" + step["key"] + "}")

    def _find_control(self, step: dict):
        """Locate a control by window title + control identifiers."""
        win_title = step.get("window_title", "")
        ctrl_name = step.get("control_name") or None
        auto_id   = step.get("auto_id") or None
        ctrl_type = step.get("control_type") or None

        desktop = _PwaDesktop(backend="uia")

        # Find window (partial title match)
        wins = desktop.windows(title_re=f".*{win_title}.*") if win_title else []
        if not wins:
            raise RuntimeError(
                f"Window not found: {win_title!r}\n"
                f"Step: {step.get('description')}"
            )
        win = wins[0]

        # Build search criteria
        criteria: dict = {}
        if auto_id:   criteria["auto_id"] = auto_id
        if ctrl_name: criteria["name"]    = ctrl_name
        if ctrl_type: criteria["control_type"] = ctrl_type

        if not criteria:
            raise RuntimeError(
                f"Insufficient control identifiers in step: {step.get('description')}\n"
                f"Need at least one of: auto_id, control_name, control_type"
            )

        try:
            return win.child_window(**criteria).wrapper_object()
        except Exception as exc:
            raise RuntimeError(
                f"Control not found in window {win_title!r}.\n"
                f"Criteria: {criteria}\n"
                f"Step: {step.get('description')}\n"
                f"Underlying error: {exc}"
            )

    @staticmethod
    def _format_error(step: dict, idx: int, exc: Exception) -> str:
        import json
        return (
            f"Desktop playback failed at step {idx + 1}: "
            f"{step.get('description', step.get('type'))}\n\n"
            f"Error: {exc}\n\n"
            f"Step detail:\n{json.dumps(step, indent=2, default=str)}"
        )
