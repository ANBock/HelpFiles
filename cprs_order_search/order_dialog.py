"""
Dynamic order dialog — mirrors the CPRS order entry experience.

When the user selects an orderable item, this module:
  1. Calls ORWDXM PROMPTS to get the dialog definition from VistA
  2. Renders each prompt as the appropriate tkinter widget
  3. Evaluates conditional prompt visibility after each field change
  4. Validates required fields before allowing submission
  5. Calls ORWDX SEND to submit the completed order

Prompt types understood (from ORWDXM PROMPTS response):
    1 = Free text
    2 = Date/time
    3 = Numeric
    4 = Set of codes (dropdown)
    5 = Pointer (lookup in a VistA file — uses live search)
    6 = Word processing (multi-line text)
    7 = Yes/No
"""

import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext
from dataclasses import dataclass, field
from typing import Optional, Callable


# ---------------------------------------------------------------------------
# Data structures for dialog prompts
# ---------------------------------------------------------------------------

@dataclass
class Prompt:
    sequence: int          # display order
    id: str                # prompt identifier (used in ORWDX SEND payload)
    label: str             # display label
    prompt_type: int       # 1–7 see module docstring
    required: bool
    default: str
    choices: list[tuple[str, str]]   # [(code, display), ...]  for type 4
    condition: str         # condition expression (raw from VistA)
    response: str = ""     # user-entered value
    widget: Optional[tk.Widget] = field(default=None, repr=False)
    row_frame: Optional[tk.Frame] = field(default=None, repr=False)


def _parse_prompts(raw_rows: list[str]) -> list[Prompt]:
    """
    Parse the ORWDXM PROMPTS response into Prompt objects.

    Each row format (approximate, varies by VistA version):
        seq^id^label^type^required^default^choices^condition
    Choices (for type 4): code1:display1;code2:display2;...
    """
    prompts = []
    for row in raw_rows:
        if not row.strip():
            continue
        parts = row.split("^")
        if len(parts) < 4:
            continue
        try:
            seq = int(parts[0]) if parts[0].isdigit() else len(prompts)
            pid = parts[1].strip()
            label = parts[2].strip() or pid
            ptype = int(parts[3]) if parts[3].isdigit() else 1
            required = (parts[4].strip() == "1") if len(parts) > 4 else False
            default = parts[5].strip() if len(parts) > 5 else ""
            choices_raw = parts[6].strip() if len(parts) > 6 else ""
            condition = parts[7].strip() if len(parts) > 7 else ""

            choices = []
            if choices_raw:
                for pair in choices_raw.split(";"):
                    if ":" in pair:
                        code, display = pair.split(":", 1)
                        choices.append((code.strip(), display.strip()))

            prompts.append(Prompt(
                sequence=seq,
                id=pid,
                label=label,
                prompt_type=ptype,
                required=required,
                default=default,
                choices=choices,
                condition=condition,
            ))
        except (ValueError, IndexError):
            continue

    prompts.sort(key=lambda p: p.sequence)
    return prompts


def _eval_condition(condition: str, prompt_map: dict[str, "Prompt"]) -> bool:
    """
    Evaluate a simple VistA condition expression to decide if a prompt is visible.
    Conditions look like: "PROMPT_ID=value" or "" (always show).
    More complex conditional logic is approximated.
    """
    if not condition:
        return True
    # Simple equality: ID=value
    if "=" in condition and not any(op in condition for op in [">", "<", "!"]):
        parts = condition.split("=", 1)
        pid = parts[0].strip()
        val = parts[1].strip()
        if pid in prompt_map:
            return prompt_map[pid].response.strip() == val
    # Default: show the prompt
    return True


# ---------------------------------------------------------------------------
# Order dialog window
# ---------------------------------------------------------------------------

class OrderDialog(tk.Toplevel):
    """
    Modal order-entry dialog driven by the VistA ORWDXM PROMPTS response.

    on_order_placed(payload) is called if the order is successfully submitted.
    """

    def __init__(
        self,
        parent: tk.Widget,
        session,
        item,           # OrderableItem
        patient_dfn: str,
        on_order_placed: Optional[Callable] = None,
    ):
        super().__init__(parent)
        self.session = session
        self.item = item
        self.patient_dfn = patient_dfn
        self.on_order_placed = on_order_placed

        self.title(f"Order: {item.name}")
        self.resizable(True, True)
        self.grab_set()  # modal
        self.minsize(480, 300)

        self._prompts: list[Prompt] = []
        self._prompt_map: dict[str, Prompt] = {}

        self._build_ui()
        self._load_prompts()

        # Center over parent
        self.update_idletasks()
        x = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{x}+{y}")

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        # Header
        hdr = tk.Frame(self, bg="#003366")
        hdr.grid(row=0, column=0, sticky="ew")
        tk.Label(
            hdr,
            text=self.item.name,
            bg="#003366",
            fg="white",
            font=("Arial", 11, "bold"),
            padx=10,
            pady=6,
        ).pack(side="left")
        tk.Label(
            hdr,
            text=f"[{self.item.order_type}]",
            bg="#003366",
            fg="#aaccff",
            font=("Arial", 9),
            padx=6,
        ).pack(side="left")

        # Scrollable prompts area
        outer = tk.Frame(self)
        outer.grid(row=1, column=0, sticky="nsew", padx=10, pady=6)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(0, weight=1)

        canvas = tk.Canvas(outer, highlightthickness=0)
        scrollbar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        self._prompts_frame = tk.Frame(canvas)
        self._prompts_frame.columnconfigure(1, weight=1)

        self._prompts_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.create_window((0, 0), window=self._prompts_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)

        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        outer.rowconfigure(0, weight=1)
        outer.columnconfigure(0, weight=1)

        # Loading label (replaced once prompts arrive)
        self._loading_label = tk.Label(
            self._prompts_frame,
            text="Loading dialog from VistA...",
            fg="gray",
            font=("Arial", 10, "italic"),
        )
        self._loading_label.grid(row=0, column=0, columnspan=2, padx=10, pady=20)

        # Button bar
        btn_bar = tk.Frame(self)
        btn_bar.grid(row=2, column=0, sticky="ew", padx=10, pady=(0, 10))

        self._place_btn = tk.Button(
            btn_bar,
            text="Place Order",
            bg="#006600",
            fg="white",
            font=("Arial", 10, "bold"),
            padx=14,
            pady=4,
            state="disabled",
            command=self._on_place,
        )
        self._place_btn.pack(side="right", padx=(6, 0))

        tk.Button(
            btn_bar,
            text="Cancel",
            padx=10,
            pady=4,
            command=self.destroy,
        ).pack(side="right")

        self._status_var = tk.StringVar()
        tk.Label(btn_bar, textvariable=self._status_var, fg="red").pack(side="left")

    # ------------------------------------------------------------------
    # Prompt loading
    # ------------------------------------------------------------------

    def _load_prompts(self):
        """Fetch dialog prompts from VistA and render them."""
        self.after(50, self._fetch_prompts)

    def _fetch_prompts(self):
        try:
            # Get form ID for the dialog
            form_id = self.session.rpc("ORWDXM FORMID", self.item.dialog_ien).strip()
            # Get prompts
            rows = self.session.rpc_list("ORWDXM PROMPTS", self.item.dialog_ien, form_id or "0")
        except Exception as e:
            self._loading_label.config(
                text=f"Could not load dialog from VistA:\n{e}",
                fg="red",
            )
            return

        self._prompts = _parse_prompts(rows)
        self._prompt_map = {p.id: p for p in self._prompts}

        if not self._prompts:
            # No prompts returned — show a simple free-text note field as fallback
            self._prompts = [Prompt(
                sequence=1,
                id="COMMENT",
                label="Order details",
                prompt_type=6,
                required=False,
                default="",
                choices=[],
                condition="",
            )]
            self._prompt_map = {"COMMENT": self._prompts[0]}

        self._loading_label.destroy()
        self._render_prompts()

    def _render_prompts(self):
        frame = self._prompts_frame
        for row_idx, prompt in enumerate(self._prompts):
            rf = tk.Frame(frame)
            rf.grid(row=row_idx, column=0, columnspan=2, sticky="ew", padx=4, pady=2)
            rf.columnconfigure(1, weight=1)
            prompt.row_frame = rf

            label_text = f"{'*' if prompt.required else ' '} {prompt.label}:"
            lbl = tk.Label(rf, text=label_text, width=22, anchor="e", font=("Arial", 9))
            lbl.grid(row=0, column=0, sticky="e", padx=(0, 6))

            widget = self._make_widget(rf, prompt)
            widget.grid(row=0, column=1, sticky="ew", padx=(0, 4))
            prompt.widget = widget

            # Set default value
            if prompt.default:
                self._set_widget_value(prompt, prompt.default)

        # Apply conditional visibility
        self._update_visibility()
        self._validate()

    def _make_widget(self, parent: tk.Frame, prompt: Prompt) -> tk.Widget:
        change_cb = lambda *_: self._on_field_change()

        if prompt.prompt_type == 4 and prompt.choices:
            # Dropdown (set of codes)
            var = tk.StringVar()
            prompt._var = var
            display_values = [d for _, d in prompt.choices]
            w = ttk.Combobox(parent, textvariable=var, values=display_values, state="readonly")
            var.trace_add("write", change_cb)
            return w

        elif prompt.prompt_type == 6:
            # Multi-line word processing
            w = scrolledtext.ScrolledText(parent, height=4, wrap="word", font=("Arial", 9))
            w.bind("<<Modified>>", lambda e: (w.edit_modified(False), change_cb()))
            return w

        elif prompt.prompt_type == 7:
            # Yes/No
            var = tk.StringVar()
            prompt._var = var
            f = tk.Frame(parent)
            tk.Radiobutton(f, text="Yes", variable=var, value="YES", command=change_cb).pack(side="left")
            tk.Radiobutton(f, text="No",  variable=var, value="NO",  command=change_cb).pack(side="left")
            return f

        elif prompt.prompt_type == 5:
            # Pointer / lookup — text entry with hint
            var = tk.StringVar()
            prompt._var = var
            w = tk.Entry(parent, textvariable=var, font=("Arial", 9))
            var.trace_add("write", change_cb)
            return w

        else:
            # Free text, date, numeric (types 1, 2, 3)
            var = tk.StringVar()
            prompt._var = var
            w = tk.Entry(parent, textvariable=var, font=("Arial", 9))
            var.trace_add("write", change_cb)
            return w

    def _set_widget_value(self, prompt: Prompt, value: str):
        if hasattr(prompt, "_var"):
            if prompt.prompt_type == 4 and prompt.choices:
                # Map code → display
                for code, display in prompt.choices:
                    if code == value:
                        prompt._var.set(display)
                        return
                prompt._var.set(value)
            else:
                prompt._var.set(value)
        elif prompt.prompt_type == 6 and isinstance(prompt.widget, scrolledtext.ScrolledText):
            prompt.widget.delete("1.0", "end")
            prompt.widget.insert("1.0", value)

    def _get_widget_value(self, prompt: Prompt) -> str:
        if hasattr(prompt, "_var"):
            val = prompt._var.get().strip()
            # For dropdowns, map display back to code
            if prompt.prompt_type == 4 and prompt.choices:
                for code, display in prompt.choices:
                    if display == val:
                        return code
            return val
        elif prompt.prompt_type == 6 and isinstance(prompt.widget, scrolledtext.ScrolledText):
            return prompt.widget.get("1.0", "end-1c").strip()
        return ""

    # ------------------------------------------------------------------
    # Field change / visibility / validation
    # ------------------------------------------------------------------

    def _on_field_change(self):
        # Update response values
        for p in self._prompts:
            p.response = self._get_widget_value(p)
        self._update_visibility()
        self._validate()

    def _update_visibility(self):
        for p in self._prompts:
            if p.row_frame:
                visible = _eval_condition(p.condition, self._prompt_map)
                if visible:
                    p.row_frame.grid()
                else:
                    p.row_frame.grid_remove()

    def _validate(self):
        """Enable Place Order only when all required visible prompts are filled."""
        errors = []
        for p in self._prompts:
            if not p.required:
                continue
            if p.row_frame and not p.row_frame.winfo_ismapped():
                continue  # hidden conditional prompt
            val = self._get_widget_value(p)
            if not val:
                errors.append(p.label)

        if errors:
            self._status_var.set(f"Required: {', '.join(errors)}")
            self._place_btn.config(state="disabled")
        else:
            self._status_var.set("")
            self._place_btn.config(state="normal")

    # ------------------------------------------------------------------
    # Order submission
    # ------------------------------------------------------------------

    def _on_place(self):
        self._place_btn.config(state="disabled", text="Placing...")
        self.update_idletasks()
        try:
            self._submit_order()
        except Exception as e:
            messagebox.showerror("Order Error", str(e), parent=self)
            self._place_btn.config(state="normal", text="Place Order")

    def _submit_order(self):
        """
        Build the ORWDX SEND payload and call it.

        ORWDX SEND parameter format (array):
            "DFN" -> patient DFN
            "DIALOG" -> dialog IEN
            "ITEM" -> orderable item IEN
            prompt_id -> value
            ...
        """
        payload: dict[str, str] = {
            "DFN":    self.patient_dfn,
            "DIALOG": self.item.dialog_ien,
            "ITEM":   self.item.ien,
        }

        for p in self._prompts:
            # Only include prompts that are currently visible
            if p.row_frame and not p.row_frame.winfo_ismapped():
                continue
            val = self._get_widget_value(p)
            if val:
                payload[p.id] = val

        result = self.session.rpc("ORWDX SEND", payload)

        if result.startswith("0") or "ERROR" in result.upper():
            raise RuntimeError(f"VistA returned an error:\n{result}")

        messagebox.showinfo(
            "Order Placed",
            f"'{self.item.name}' has been placed.\n\n"
            "The order is now in CPRS as an unsigned order.\n"
            "Open CPRS to review and sign it.",
            parent=self,
        )

        if self.on_order_placed:
            self.on_order_placed(payload)
        self.destroy()
