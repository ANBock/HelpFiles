"""
Floating tkinter GUI for the Web / Desktop Automation Recorder.

Layout (always-on-top compact window, 4 notebook tabs):
  Record   – choose driver, enter source/action name, start/stop
  Play     – pick source → action, supply variables, play back
  Sequences – build chains of actions, run them
  Export   – export an action or sequence to a .py file

Global hotkeys (via pynput when available, tkinter fallback otherwise):
  F1  → Start recording
  F12 → Stop  recording
"""
from __future__ import annotations

import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk
from typing import Callable

# Local modules (imported lazily where needed to avoid hard dependency errors)


# ═════════════════════════════════════════════════════════════════════════════
# Helpers
# ═════════════════════════════════════════════════════════════════════════════

def _grid(widget, row, col, **kw):
    kw.setdefault("padx", 4)
    kw.setdefault("pady", 2)
    kw.setdefault("sticky", "ew")
    widget.grid(row=row, column=col, **kw)


def _label(parent, text, **kw) -> ttk.Label:
    return ttk.Label(parent, text=text, **kw)


def _btn(parent, text, cmd, **kw) -> ttk.Button:
    return ttk.Button(parent, text=text, command=cmd, **kw)


# ═════════════════════════════════════════════════════════════════════════════
# Variable editor dialog
# ═════════════════════════════════════════════════════════════════════════════

class VariableDialog(tk.Toplevel):
    """
    Simple dialog listing all variables for an action.
    Returns {name: value} on confirm, None on cancel.
    """

    def __init__(self, parent, var_defs: list[dict], title="Set Variables"):
        super().__init__(parent)
        self.title(title)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self._result: dict | None = None
        self._entries: dict[str, tk.StringVar] = {}

        frm = ttk.Frame(self, padding=10)
        frm.pack(fill="both", expand=True)

        if not var_defs:
            ttk.Label(frm, text="This action has no variables.").pack(pady=10)
        else:
            for row, vdef in enumerate(var_defs):
                name = vdef["name"]
                desc = vdef.get("description", "")
                dflt = vdef.get("default", "")
                lbl_text = f"{name}" + (f"  ({desc})" if desc else "")
                ttk.Label(frm, text=lbl_text).grid(row=row, column=0, sticky="w", padx=4, pady=3)
                sv = tk.StringVar(value=dflt)
                self._entries[name] = sv
                ent = ttk.Entry(frm, textvariable=sv, width=35)
                # Mask password-like variable names
                if any(k in name.lower() for k in ("password", "pass", "secret", "token", "key", "code")):
                    ent.config(show="*")
                ent.grid(row=row, column=1, padx=4, pady=3)

        btn_row = ttk.Frame(frm)
        btn_row.grid(row=len(var_defs) + 1, column=0, columnspan=2, pady=(8, 0))
        ttk.Button(btn_row, text="OK",     command=self._ok).pack(side="left",  padx=4)
        ttk.Button(btn_row, text="Cancel", command=self.destroy).pack(side="left", padx=4)

        self.bind("<Return>", lambda _: self._ok())
        self.bind("<Escape>", lambda _: self.destroy())
        self.wait_window()

    def _ok(self):
        self._result = {name: sv.get() for name, sv in self._entries.items()}
        self.destroy()

    @property
    def result(self) -> dict | None:
        return self._result


# ═════════════════════════════════════════════════════════════════════════════
# Step log widget (shared across Record and Play tabs)
# ═════════════════════════════════════════════════════════════════════════════

class StepLog(ttk.Frame):
    def __init__(self, parent, **kw):
        super().__init__(parent, **kw)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self._txt = scrolledtext.ScrolledText(
            self, height=10, wrap="word", state="disabled",
            font=("Courier", 9), bg="#1e1e1e", fg="#d4d4d4",
        )
        self._txt.grid(row=0, column=0, sticky="nsew")
        ttk.Button(self, text="Clear", command=self.clear).grid(row=1, column=0, sticky="e", pady=(2, 0))

    def append(self, text: str):
        self._txt.config(state="normal")
        self._txt.insert("end", text + "\n")
        self._txt.see("end")
        self._txt.config(state="disabled")

    def update_last(self, text: str):
        """Replace the last line (used for merging fill updates)."""
        self._txt.config(state="normal")
        self._txt.delete("end-2l", "end-1l")
        self._txt.insert("end", text + "\n")
        self._txt.see("end")
        self._txt.config(state="disabled")

    def clear(self):
        self._txt.config(state="normal")
        self._txt.delete("1.0", "end")
        self._txt.config(state="disabled")


# ═════════════════════════════════════════════════════════════════════════════
# Record Tab
# ═════════════════════════════════════════════════════════════════════════════

class RecordTab(ttk.Frame):
    def __init__(self, parent, app: "RecorderApp"):
        super().__init__(parent, padding=6)
        self._app = app
        self.columnconfigure(1, weight=1)
        self._build()

    def _build(self):
        # Driver selection
        _label(self, "Driver:").grid(row=0, column=0, sticky="w", padx=4, pady=2)
        self._driver = tk.StringVar(value="web")
        drv_frm = ttk.Frame(self)
        drv_frm.grid(row=0, column=1, sticky="w", padx=4, pady=2)
        ttk.Radiobutton(drv_frm, text="Web (Playwright)", variable=self._driver,
                        value="web", command=self._on_driver_change).pack(side="left")
        ttk.Radiobutton(drv_frm, text="Desktop (pywinauto)", variable=self._driver,
                        value="desktop", command=self._on_driver_change).pack(side="left", padx=8)

        # Source / URL / exe path
        self._src_label = _label(self, "Start URL:")
        self._src_label.grid(row=1, column=0, sticky="w", padx=4, pady=2)
        self._src_var = tk.StringVar()
        self._src_entry = ttk.Entry(self, textvariable=self._src_var)
        self._src_entry.grid(row=1, column=1, sticky="ew", padx=4, pady=2)

        # Action name
        _label(self, "Action name:").grid(row=2, column=0, sticky="w", padx=4, pady=2)
        self._action_var = tk.StringVar()
        ttk.Entry(self, textvariable=self._action_var).grid(row=2, column=1, sticky="ew", padx=4, pady=2)

        # Source display name (optional)
        _label(self, "Source label:").grid(row=3, column=0, sticky="w", padx=4, pady=2)
        self._src_name_var = tk.StringVar()
        ttk.Entry(self, textvariable=self._src_name_var).grid(row=3, column=1, sticky="ew", padx=4, pady=2)

        # Record buttons
        btn_frm = ttk.Frame(self)
        btn_frm.grid(row=4, column=0, columnspan=2, pady=6)
        self._start_btn = _btn(btn_frm, "▶ Start Recording  [F1]", self._app.start_recording)
        self._start_btn.pack(side="left", padx=4)
        self._stop_btn  = _btn(btn_frm, "■ Stop Recording  [F12]", self._app.stop_recording)
        self._stop_btn.pack(side="left", padx=4)
        self._stop_btn.config(state="disabled")

        # Step log
        ttk.Separator(self).grid(row=5, column=0, columnspan=2, sticky="ew", pady=4)
        _label(self, "Recorded steps:").grid(row=6, column=0, columnspan=2, sticky="w", padx=4)
        self.log = StepLog(self)
        self.log.grid(row=7, column=0, columnspan=2, sticky="nsew", padx=4)
        self.rowconfigure(7, weight=1)

    def _on_driver_change(self):
        if self._driver.get() == "web":
            self._src_label.config(text="Start URL:")
            self._src_var.set("")
        else:
            self._src_label.config(text="App name/key:")
            self._src_var.set("")

    @property
    def driver(self) -> str:
        return self._driver.get()

    @property
    def source_key(self) -> str:
        return self._src_var.get().strip()

    @property
    def action_name(self) -> str:
        return self._action_var.get().strip()

    @property
    def source_label(self) -> str:
        return self._src_name_var.get().strip() or self.source_key

    def set_recording(self, active: bool):
        self._start_btn.config(state="disabled" if active else "normal")
        self._stop_btn.config(state="normal"   if active else "disabled")


# ═════════════════════════════════════════════════════════════════════════════
# Play Tab
# ═════════════════════════════════════════════════════════════════════════════

class PlayTab(ttk.Frame):
    def __init__(self, parent, app: "RecorderApp"):
        super().__init__(parent, padding=6)
        self._app = app
        self.columnconfigure(1, weight=1)
        self._build()

    def _build(self):
        _label(self, "Source:").grid(row=0, column=0, sticky="w", padx=4, pady=2)
        self._src_var = tk.StringVar()
        self._src_cb  = ttk.Combobox(self, textvariable=self._src_var, state="readonly", width=35)
        self._src_cb.grid(row=0, column=1, sticky="ew", padx=4, pady=2)
        self._src_cb.bind("<<ComboboxSelected>>", self._on_source_change)

        _label(self, "Action:").grid(row=1, column=0, sticky="w", padx=4, pady=2)
        self._act_var = tk.StringVar()
        self._act_cb  = ttk.Combobox(self, textvariable=self._act_var, state="readonly", width=35)
        self._act_cb.grid(row=1, column=1, sticky="ew", padx=4, pady=2)

        btn_frm = ttk.Frame(self)
        btn_frm.grid(row=2, column=0, columnspan=2, pady=6)
        self._play_btn = _btn(btn_frm, "▶ Play", self._app.play_action)
        self._play_btn.pack(side="left", padx=4)
        self._vars_btn = _btn(btn_frm, "⚙ Variables", self._app.edit_play_variables)
        self._vars_btn.pack(side="left", padx=4)
        self._abort_btn = _btn(btn_frm, "■ Abort", self._app.abort_playback)
        self._abort_btn.pack(side="left", padx=4)
        self._auth_btn = _btn(btn_frm, "✓ Continue (auth)", self._app.auth_continue)
        self._auth_btn.pack(side="left", padx=4)
        self._auth_btn.config(state="disabled")

        ttk.Separator(self).grid(row=3, column=0, columnspan=2, sticky="ew", pady=4)
        _label(self, "Playback log:").grid(row=4, column=0, columnspan=2, sticky="w", padx=4)
        self.log = StepLog(self)
        self.log.grid(row=5, column=0, columnspan=2, sticky="nsew", padx=4)
        self.rowconfigure(5, weight=1)

    def _on_source_change(self, _=None):
        self._app.refresh_action_dropdown(self._src_var.get())

    def set_sources(self, sources: list[str]):
        self._src_cb["values"] = sources
        if sources and self._src_var.get() not in sources:
            self._src_var.set(sources[0])
            self._app.refresh_action_dropdown(sources[0])

    def set_actions(self, actions: list[str]):
        self._act_cb["values"] = actions
        if actions:
            self._act_var.set(actions[0])

    def set_auth_waiting(self, waiting: bool):
        self._auth_btn.config(state="normal" if waiting else "disabled")

    @property
    def selected_source(self) -> str:
        return self._src_var.get()

    @property
    def selected_action(self) -> str:
        return self._act_var.get()


# ═════════════════════════════════════════════════════════════════════════════
# Sequences Tab
# ═════════════════════════════════════════════════════════════════════════════

class SequencesTab(ttk.Frame):
    def __init__(self, parent, app: "RecorderApp"):
        super().__init__(parent, padding=6)
        self._app = app
        self.columnconfigure(0, weight=1)
        self.columnconfigure(1, weight=0)
        self._build()

    def _build(self):
        top = ttk.Frame(self)
        top.grid(row=0, column=0, columnspan=2, sticky="ew")
        top.columnconfigure(1, weight=1)

        _label(top, "Sequence:").grid(row=0, column=0, sticky="w", padx=4, pady=2)
        self._seq_var = tk.StringVar()
        self._seq_cb  = ttk.Combobox(top, textvariable=self._seq_var, width=28)
        self._seq_cb.grid(row=0, column=1, sticky="ew", padx=4, pady=2)
        self._seq_cb.bind("<<ComboboxSelected>>", self._on_seq_select)

        bf = ttk.Frame(self)
        bf.grid(row=1, column=0, columnspan=2, sticky="ew", pady=4)
        _btn(bf, "New",    self._new_seq).pack(side="left",  padx=2)
        _btn(bf, "Save",   self._save_seq).pack(side="left", padx=2)
        _btn(bf, "Delete", self._del_seq).pack(side="left",  padx=2)
        _btn(bf, "▶ Run",  self._app.run_sequence).pack(side="right", padx=2)

        ttk.Separator(self).grid(row=2, column=0, columnspan=2, sticky="ew", pady=4)

        # Available actions (left)
        _label(self, "Available actions:").grid(row=3, column=0, sticky="w", padx=4)
        self._avail = tk.Listbox(self, height=8, exportselection=False)
        self._avail.grid(row=4, column=0, sticky="nsew", padx=4)
        self.rowconfigure(4, weight=1)

        # Sequence steps (right)
        _label(self, "Sequence steps:").grid(row=3, column=1, sticky="w", padx=4)
        self._steps_lb = tk.Listbox(self, height=8, exportselection=False)
        self._steps_lb.grid(row=4, column=1, sticky="nsew", padx=4)

        mid = ttk.Frame(self)
        mid.grid(row=5, column=0, columnspan=2, pady=4)
        _btn(mid, "Add →",     self._add_step).pack(side="left",  padx=2)
        _btn(mid, "← Remove",  self._remove_step).pack(side="left", padx=2)
        _btn(mid, "▲ Up",      self._move_up).pack(side="left",   padx=2)
        _btn(mid, "▼ Down",    self._move_down).pack(side="left",  padx=2)

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _new_seq(self):
        name = simpledialog.askstring("New Sequence", "Sequence name:", parent=self)
        if name:
            self._seq_var.set(name)
            self._steps_lb.delete(0, "end")

    def _save_seq(self):
        self._app.save_sequence(self._seq_var.get(), list(self._steps_lb.get(0, "end")))

    def _del_seq(self):
        self._app.delete_sequence(self._seq_var.get())

    def _on_seq_select(self, _=None):
        self._app.load_sequence_into_editor(self._seq_var.get())

    def _add_step(self):
        sel = self._avail.curselection()
        if sel:
            self._steps_lb.insert("end", self._avail.get(sel[0]))

    def _remove_step(self):
        sel = self._steps_lb.curselection()
        if sel:
            self._steps_lb.delete(sel[0])

    def _move_up(self):
        sel = self._steps_lb.curselection()
        if sel and sel[0] > 0:
            i = sel[0]
            text = self._steps_lb.get(i)
            self._steps_lb.delete(i)
            self._steps_lb.insert(i - 1, text)
            self._steps_lb.selection_set(i - 1)

    def _move_down(self):
        sel = self._steps_lb.curselection()
        if sel and sel[0] < self._steps_lb.size() - 1:
            i = sel[0]
            text = self._steps_lb.get(i)
            self._steps_lb.delete(i)
            self._steps_lb.insert(i + 1, text)
            self._steps_lb.selection_set(i + 1)

    # ── Public interface ──────────────────────────────────────────────────────

    def refresh_available(self, entries: list[str]):
        """entries = ["source_key :: action_name", ...]"""
        self._avail.delete(0, "end")
        for e in entries:
            self._avail.insert("end", e)

    def refresh_sequences(self, names: list[str]):
        self._seq_cb["values"] = names
        if names and self._seq_var.get() not in names:
            self._seq_var.set(names[0])

    def set_sequence_steps(self, steps: list[str]):
        self._steps_lb.delete(0, "end")
        for s in steps:
            self._steps_lb.insert("end", s)

    @property
    def current_sequence_name(self) -> str:
        return self._seq_var.get().strip()

    @property
    def current_steps(self) -> list[str]:
        return list(self._steps_lb.get(0, "end"))


# ═════════════════════════════════════════════════════════════════════════════
# Export Tab
# ═════════════════════════════════════════════════════════════════════════════

class ExportTab(ttk.Frame):
    def __init__(self, parent, app: "RecorderApp"):
        super().__init__(parent, padding=6)
        self._app = app
        self.columnconfigure(1, weight=1)
        self._build()

    def _build(self):
        _label(self, "Source:").grid(row=0, column=0, sticky="w", padx=4, pady=2)
        self._src_var = tk.StringVar()
        self._src_cb  = ttk.Combobox(self, textvariable=self._src_var, state="readonly", width=35)
        self._src_cb.grid(row=0, column=1, sticky="ew", padx=4, pady=2)
        self._src_cb.bind("<<ComboboxSelected>>", self._on_src_change)

        _label(self, "Action:").grid(row=1, column=0, sticky="w", padx=4, pady=2)
        self._act_var = tk.StringVar()
        self._act_cb  = ttk.Combobox(self, textvariable=self._act_var, state="readonly", width=35)
        self._act_cb.grid(row=1, column=1, sticky="ew", padx=4, pady=2)

        _label(self, "Sequence:").grid(row=2, column=0, sticky="w", padx=4, pady=2)
        self._seq_var = tk.StringVar()
        self._seq_cb  = ttk.Combobox(self, textvariable=self._seq_var, state="readonly", width=35)
        self._seq_cb.grid(row=2, column=1, sticky="ew", padx=4, pady=2)

        bf = ttk.Frame(self)
        bf.grid(row=3, column=0, columnspan=2, pady=8)
        _btn(bf, "Export Action → .py",   self._app.export_action).pack(side="left",  padx=4)
        _btn(bf, "Export Sequence → .py", self._app.export_sequence).pack(side="left", padx=4)

        ttk.Separator(self).grid(row=4, column=0, columnspan=2, sticky="ew", pady=4)
        _label(self, "Preview:").grid(row=5, column=0, columnspan=2, sticky="w", padx=4)
        self._preview = scrolledtext.ScrolledText(
            self, height=16, wrap="none", state="disabled",
            font=("Courier", 9), bg="#1e1e1e", fg="#d4d4d4",
        )
        self._preview.grid(row=6, column=0, columnspan=2, sticky="nsew", padx=4)
        self.rowconfigure(6, weight=1)

    def _on_src_change(self, _=None):
        self._app.refresh_export_action_dropdown(self._src_var.get())

    def set_sources(self, sources: list[str]):
        self._src_cb["values"] = sources
        if sources:
            self._src_var.set(sources[0])
            self._app.refresh_export_action_dropdown(sources[0])

    def set_actions(self, actions: list[str]):
        self._act_cb["values"] = actions
        if actions:
            self._act_var.set(actions[0])

    def set_sequences(self, seqs: list[str]):
        self._seq_cb["values"] = seqs
        if seqs:
            self._seq_var.set(seqs[0])

    def show_preview(self, code: str):
        self._preview.config(state="normal")
        self._preview.delete("1.0", "end")
        self._preview.insert("1.0", code)
        self._preview.config(state="disabled")

    @property
    def selected_source(self) -> str:
        return self._src_var.get()

    @property
    def selected_action(self) -> str:
        return self._act_var.get()

    @property
    def selected_sequence(self) -> str:
        return self._seq_var.get()


# ═════════════════════════════════════════════════════════════════════════════
# Main Application
# ═════════════════════════════════════════════════════════════════════════════

class RecorderApp:
    def __init__(self, root: tk.Tk):
        self._root = root
        self._root.title("Automation Recorder")
        self._root.attributes("-topmost", True)
        self._root.resizable(True, True)
        self._root.minsize(480, 400)

        # State
        self._step_queue: queue.Queue = queue.Queue()
        self._store: dict = {}
        self._play_variables: dict = {}
        self._recorder = None   # WebRecorder or DesktopRecorder
        self._web_player = None
        self._desktop_player = None
        self._recording = False

        self._load_store()
        self._build_ui()
        self._install_hotkeys()
        self._poll_queue()
        self.refresh_all_dropdowns()

    # ── UI construction ───────────────────────────────────────────────────────

    def _build_ui(self):
        nb = ttk.Notebook(self._root)
        nb.pack(fill="both", expand=True, padx=4, pady=4)

        self._rec_tab  = RecordTab(nb, self)
        self._play_tab = PlayTab(nb, self)
        self._seq_tab  = SequencesTab(nb, self)
        self._exp_tab  = ExportTab(nb, self)

        nb.add(self._rec_tab,  text=" Record ")
        nb.add(self._play_tab, text=" Play ")
        nb.add(self._seq_tab,  text=" Sequences ")
        nb.add(self._exp_tab,  text=" Export ")

        # Status bar
        self._status_var = tk.StringVar(value="Ready.")
        status = ttk.Label(self._root, textvariable=self._status_var,
                           relief="sunken", anchor="w", padding=(4, 2))
        status.pack(fill="x", side="bottom")

    # ── Hotkey installation ───────────────────────────────────────────────────

    def _install_hotkeys(self):
        # tkinter bindings (work when this window is focused)
        self._root.bind("<F1>",  lambda _: self.start_recording())
        self._root.bind("<F12>", lambda _: self.stop_recording())

        # Global hotkeys via pynput (work even when browser is focused)
        try:
            from pynput import keyboard as _kb

            def _on_press(key):
                if key == _kb.Key.f1:
                    self._root.after(0, self.start_recording)
                elif key == _kb.Key.f12:
                    self._root.after(0, self.stop_recording)

            listener = _kb.Listener(on_press=_on_press)
            listener.daemon = True
            listener.start()
        except Exception:
            pass  # pynput not available; tkinter-only hotkeys still work

    # ── Store management ──────────────────────────────────────────────────────

    def _load_store(self):
        import action_store as ast
        self._store = ast.load()

    def _save_store(self):
        import action_store as ast
        ast.save(self._store)

    # ── Recording ─────────────────────────────────────────────────────────────

    def start_recording(self):
        if self._recording:
            return
        tab = self._rec_tab
        driver = tab.driver
        src_key = tab.source_key
        action_name = tab.action_name

        if not src_key:
            messagebox.showerror("Missing info", "Please enter a Source URL or App name.")
            return
        if not action_name:
            messagebox.showerror("Missing info", "Please enter an Action name.")
            return

        self._recording = True
        tab.set_recording(True)
        tab.log.clear()
        self._set_status(f"Starting {driver} recording…")

        if driver == "web":
            from web_driver import WebRecorder
            self._recorder = WebRecorder(self._step_queue, self._set_status)
            self._recorder.start(src_key)
        else:
            from desktop_driver import DesktopRecorder
            self._recorder = DesktopRecorder(self._step_queue, self._set_status)
            try:
                self._recorder.start(src_key if driver == "desktop" else "")
            except RuntimeError as exc:
                messagebox.showerror("Desktop recording error", str(exc))
                self._recording = False
                tab.set_recording(False)
                return

    def stop_recording(self):
        if not self._recording:
            return
        self._recording = False
        self._rec_tab.set_recording(False)
        self._set_status("Stopping recording…")

        if self._recorder is None:
            return

        steps = self._recorder.stop()
        self._recorder = None

        if not steps:
            self._set_status("No steps recorded.")
            return

        tab = self._rec_tab
        src_key     = tab.source_key
        action_name = tab.action_name
        src_label   = tab.source_label
        driver      = tab.driver

        import action_store as ast
        import variable_manager as vm

        var_names = vm.extract_variable_names(steps)
        existing_action = ast.get_action(self._store, src_key, action_name)
        existing_vars = existing_action.get("variables", []) if existing_action else []
        var_defs = vm.build_variable_defs(var_names, existing_vars)

        source_info = {"type": driver, "name": src_label}

        ast.upsert_source(self._store, src_key, source_info)
        ast.save_action(self._store, src_key, action_name, {
            "description": f"{action_name} on {src_label}",
            "variables": var_defs,
            "steps": steps,
        })
        self._save_store()
        self._set_status(f"Saved '{action_name}' ({len(steps)} steps).")
        self.refresh_all_dropdowns()

    # ── Playback ──────────────────────────────────────────────────────────────

    def play_action(self):
        import action_store as ast
        src_key     = self._play_tab.selected_source
        action_name = self._play_tab.selected_action
        action      = ast.get_action(self._store, src_key, action_name)
        source      = ast.get_source(self._store, src_key)

        if not action:
            messagebox.showerror("Not found", "Select a valid source and action.")
            return

        # Prompt for variables if any lack a default
        var_defs = action.get("variables", [])
        if var_defs:
            dlg = VariableDialog(self._root, var_defs, title=f"Variables — {action_name}")
            if dlg.result is None:
                return
            self._play_variables = dlg.result
        else:
            self._play_variables = {}

        self._play_tab.log.clear()
        drv = source.get("type", "web")

        if drv == "web":
            from web_driver import WebPlayer
            self._web_player = WebPlayer(
                status_cb=lambda m: self._root.after(0, lambda: self._play_status(m)),
                error_cb =lambda m: self._root.after(0, lambda: self._play_error(m)),
                complete_cb=lambda: self._root.after(0, self._play_complete),
            )
            self._web_player.play(action["steps"], self._play_variables)
        else:
            from desktop_driver import DesktopPlayer
            self._desktop_player = DesktopPlayer(
                status_cb=lambda m: self._root.after(0, lambda: self._play_status(m)),
                error_cb =lambda m: self._root.after(0, lambda: self._play_error(m)),
                complete_cb=lambda: self._root.after(0, self._play_complete),
            )
            self._desktop_player.play(action["steps"], self._play_variables)

    def abort_playback(self):
        if self._web_player:
            self._web_player.abort()
        if self._desktop_player:
            self._desktop_player.abort()
        self._play_tab.set_auth_waiting(False)

    def auth_continue(self):
        if self._web_player:
            self._web_player.signal_auth_continue()
        self._play_tab.set_auth_waiting(False)

    def edit_play_variables(self):
        import action_store as ast
        src_key     = self._play_tab.selected_source
        action_name = self._play_tab.selected_action
        action      = ast.get_action(self._store, src_key, action_name)
        if not action:
            return
        dlg = VariableDialog(self._root, action.get("variables", []),
                             title=f"Variables — {action_name}")
        if dlg.result is not None:
            self._play_variables = dlg.result

    def _play_status(self, msg: str):
        self._set_status(msg)
        self._play_tab.log.append(msg)
        auth_waiting = "Authentication required" in msg or "auth" in msg.lower()
        self._play_tab.set_auth_waiting(auth_waiting)

    def _play_error(self, msg: str):
        self._play_tab.set_auth_waiting(False)
        self._set_status("Playback error — see log.")
        self._play_tab.log.append("\n── ERROR ──────────────────────────")
        self._play_tab.log.append(msg)
        messagebox.showerror("Playback Error", msg[:500] + ("…" if len(msg) > 500 else ""))

    def _play_complete(self):
        self._play_tab.set_auth_waiting(False)
        self._set_status("✓ Playback complete.")

    # ── Sequences ─────────────────────────────────────────────────────────────

    def run_sequence(self):
        import action_store as ast
        seq_name = self._seq_tab.current_sequence_name
        seq      = ast.get_sequence(self._store, seq_name)
        if not seq:
            messagebox.showerror("Not found", f"Sequence {seq_name!r} not found.")
            return

        # Collect all variables across all actions in the sequence
        all_var_defs: list[dict] = []
        seen_names: set[str] = set()
        for seq_step in seq.get("steps", []):
            action = ast.get_action(self._store, seq_step["source"], seq_step["action"])
            if action:
                for vdef in action.get("variables", []):
                    if vdef["name"] not in seen_names:
                        all_var_defs.append(vdef)
                        seen_names.add(vdef["name"])

        variables: dict = {}
        if all_var_defs:
            dlg = VariableDialog(self._root, all_var_defs, title=f"Variables — {seq_name}")
            if dlg.result is None:
                return
            variables = dlg.result

        # Run steps sequentially in a thread
        def _run():
            for seq_step in seq.get("steps", []):
                src_key  = seq_step["source"]
                act_name = seq_step["action"]
                action   = ast.get_action(self._store, src_key, act_name)
                source   = ast.get_source(self._store, src_key)
                if not action or not source:
                    self._root.after(0, lambda n=act_name: messagebox.showerror(
                        "Missing", f"Action {n!r} not found; sequence aborted."))
                    return

                done_evt  = threading.Event()
                error_box: list[str] = []

                def _status(m, _a=act_name):
                    self._root.after(0, lambda: self._set_status(f"[{_a}] {m}"))

                def _error(m):
                    error_box.append(m)
                    done_evt.set()

                def _complete():
                    done_evt.set()

                drv = source.get("type", "web")
                if drv == "web":
                    from web_driver import WebPlayer
                    player = WebPlayer(_status, _error, _complete)
                else:
                    from desktop_driver import DesktopPlayer
                    player = DesktopPlayer(_status, _error, _complete)

                player.play(action["steps"], variables)
                done_evt.wait()

                if error_box:
                    self._root.after(0, lambda m=error_box[0]: messagebox.showerror(
                        "Sequence Error", m[:500]))
                    return

        threading.Thread(target=_run, daemon=True).start()

    def save_sequence(self, name: str, step_entries: list[str]):
        if not name:
            messagebox.showerror("Missing", "Enter a sequence name.")
            return
        import action_store as ast
        steps = []
        for entry in step_entries:
            if " :: " in entry:
                src, act = entry.split(" :: ", 1)
                steps.append({"source": src.strip(), "action": act.strip()})
        ast.save_sequence(self._store, name, {"description": name, "steps": steps})
        self._save_store()
        self._set_status(f"Saved sequence '{name}'.")
        self.refresh_all_dropdowns()

    def delete_sequence(self, name: str):
        if not name:
            return
        if messagebox.askyesno("Delete", f"Delete sequence '{name}'?"):
            import action_store as ast
            ast.delete_sequence(self._store, name)
            self._save_store()
            self.refresh_all_dropdowns()

    def load_sequence_into_editor(self, name: str):
        import action_store as ast
        seq = ast.get_sequence(self._store, name)
        if seq:
            entries = [f"{s['source']} :: {s['action']}" for s in seq.get("steps", [])]
            self._seq_tab.set_sequence_steps(entries)

    # ── Export ────────────────────────────────────────────────────────────────

    def export_action(self):
        import action_store as ast
        import exporter
        src_key  = self._exp_tab.selected_source
        act_name = self._exp_tab.selected_action
        action   = ast.get_action(self._store, src_key, act_name)
        source   = ast.get_source(self._store, src_key)
        if not action:
            messagebox.showerror("Not found", "Select a valid source and action.")
            return

        drv = source.get("type", "web")
        if drv == "web":
            code = exporter.export_web_action(action, act_name, src_key)
        else:
            code = exporter.export_desktop_action(action, act_name, src_key)

        self._exp_tab.show_preview(code)
        path = filedialog.asksaveasfilename(
            defaultextension=".py",
            filetypes=[("Python files", "*.py"), ("All files", "*.*")],
            initialfile=act_name.lower().replace(" ", "_") + ".py",
        )
        if path:
            with open(path, "w", encoding="utf-8") as f:
                f.write(code)
            self._set_status(f"Exported to {path}")

    def export_sequence(self):
        import action_store as ast
        import exporter
        seq_name = self._exp_tab.selected_sequence
        seq      = ast.get_sequence(self._store, seq_name)
        if not seq:
            messagebox.showerror("Not found", "Select a valid sequence.")
            return

        code = exporter.export_sequence(seq, self._store, seq_name)
        self._exp_tab.show_preview(code)
        path = filedialog.asksaveasfilename(
            defaultextension=".py",
            filetypes=[("Python files", "*.py"), ("All files", "*.*")],
            initialfile=seq_name.lower().replace(" ", "_") + ".py",
        )
        if path:
            with open(path, "w", encoding="utf-8") as f:
                f.write(code)
            self._set_status(f"Exported to {path}")

    # ── Dropdown refresh ──────────────────────────────────────────────────────

    def refresh_all_dropdowns(self):
        import action_store as ast
        sources   = ast.get_source_keys(self._store)
        sequences = ast.get_sequence_names(self._store)

        self._play_tab.set_sources(sources)
        self._exp_tab.set_sources(sources)
        self._exp_tab.set_sequences(sequences)
        self._seq_tab.refresh_sequences(sequences)

        # Build "source :: action" pairs for the sequence editor
        all_actions = []
        for src in sources:
            for act in ast.get_action_names(self._store, src):
                all_actions.append(f"{src} :: {act}")
        self._seq_tab.refresh_available(all_actions)

    def refresh_action_dropdown(self, source_key: str):
        import action_store as ast
        actions = ast.get_action_names(self._store, source_key)
        self._play_tab.set_actions(actions)

    def refresh_export_action_dropdown(self, source_key: str):
        import action_store as ast
        actions = ast.get_action_names(self._store, source_key)
        self._exp_tab.set_actions(actions)

    # ── Queue polling (bridges recorder thread → GUI thread) ─────────────────

    def _poll_queue(self):
        try:
            while True:
                msg_type, payload = self._step_queue.get_nowait()
                if msg_type == "step":
                    self._rec_tab.log.append(
                        f"  {payload.get('type','?').upper():12}  {payload.get('description','')}"
                    )
                elif msg_type == "update_step":
                    idx, step = payload
                    self._rec_tab.log.update_last(
                        f"  {step.get('type','?').upper():12}  {step.get('description','')}"
                    )
                elif msg_type == "done":
                    pass
        except queue.Empty:
            pass
        self._root.after(100, self._poll_queue)

    # ── Misc ──────────────────────────────────────────────────────────────────

    def _set_status(self, msg: str):
        self._status_var.set(msg)

    def run(self):
        self._root.mainloop()
