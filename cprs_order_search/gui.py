"""
Main search window for CPRS Order Search.

Layout:
  ┌─────────────────────────────────────────────┐
  │ Patient: DOE,JOHN A                    [↺]  │  ← title bar / patient strip
  ├─────────────────────────────────────────────┤
  │  [🔍 Search orders...                    ]  │  ← search box
  ├─────────────────────────────────────────────┤
  │  Medications                                │
  │    Aspirin 325mg Tab                        │
  │    Aspirin 81mg Tab                         │
  │  Labs                                       │
  │    CBC w/ Differential                      │
  │    ...                                      │
  └─────────────────────────────────────────────┘

Double-click or Enter on a result opens the dynamic order dialog.
"""

import tkinter as tk
from tkinter import ttk, messagebox
import threading
from typing import Optional

from orderable_items import OrderableItemIndex, OrderableItem
from order_dialog import OrderDialog
from patient_detect import get_active_cprs_patient, resolve_patient_dfn, search_patients


PATIENT_POLL_MS = 5000   # how often to re-check the CPRS window title
SEARCH_DELAY_MS = 150    # debounce delay for search input

# Colour scheme
BG_MAIN       = "#f0f4f8"
BG_HEADER     = "#003366"
FG_HEADER     = "white"
BG_GROUP_HDR  = "#dce6f0"
FG_GROUP_HDR  = "#003366"
FG_ITEM       = "#111111"
SEL_BG        = "#cce0ff"


class SearchWindow(tk.Tk):
    def __init__(self, session, index: OrderableItemIndex):
        super().__init__()
        self.session = session
        self.index = index

        self._patient_dfn: Optional[str] = None
        self._patient_name: Optional[str] = None
        self._search_after_id: Optional[str] = None
        self._results: list[OrderableItem] = []   # flat list matching tree rows

        self.title("CPRS Order Search")
        self.configure(bg=BG_MAIN)
        self.geometry("420x560")
        self.minsize(340, 300)
        self.attributes("-topmost", True)

        self._build_ui()
        self._poll_patient()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)

        # ── Patient strip ──────────────────────────────────────────────
        self._patient_frame = tk.Frame(self, bg=BG_HEADER)
        self._patient_frame.grid(row=0, column=0, sticky="ew")
        self._patient_frame.columnconfigure(0, weight=1)

        self._patient_var = tk.StringVar(value="No patient — open CPRS or search below")
        self._patient_label = tk.Label(
            self._patient_frame,
            textvariable=self._patient_var,
            bg=BG_HEADER,
            fg=FG_HEADER,
            font=("Arial", 10, "bold"),
            anchor="w",
            padx=10,
            pady=5,
        )
        self._patient_label.grid(row=0, column=0, sticky="ew")

        self._refresh_btn = tk.Button(
            self._patient_frame,
            text="↺",
            bg=BG_HEADER,
            fg=FG_HEADER,
            relief="flat",
            font=("Arial", 12),
            padx=6,
            command=self._manual_refresh_patient,
        )
        self._refresh_btn.grid(row=0, column=1, sticky="e", padx=4)

        # ── Patient search (fallback, hidden when patient detected) ─────
        self._pt_search_frame = tk.Frame(self, bg=BG_MAIN)
        self._pt_search_frame.grid(row=1, column=0, sticky="ew", padx=8, pady=(4, 0))
        self._pt_search_frame.columnconfigure(0, weight=1)

        self._pt_search_var = tk.StringVar()
        self._pt_search_entry = tk.Entry(
            self._pt_search_frame,
            textvariable=self._pt_search_var,
            font=("Arial", 9),
            fg="gray",
        )
        self._pt_search_entry.insert(0, "Type patient name to search...")
        self._pt_search_entry.bind("<FocusIn>",  self._pt_entry_focus_in)
        self._pt_search_entry.bind("<FocusOut>", self._pt_entry_focus_out)
        self._pt_search_entry.bind("<Return>",   self._on_patient_search)
        self._pt_search_entry.grid(row=0, column=0, sticky="ew")

        self._pt_search_btn = tk.Button(
            self._pt_search_frame,
            text="Find",
            command=self._on_patient_search,
            padx=6,
        )
        self._pt_search_btn.grid(row=0, column=1, padx=(4, 0))

        # Hidden by default; shown when no CPRS patient is detected
        self._pt_search_frame.grid_remove()

        # ── Search box ──────────────────────────────────────────────────
        search_frame = tk.Frame(self, bg=BG_MAIN)
        search_frame.grid(row=2, column=0, sticky="ew", padx=8, pady=6)
        search_frame.columnconfigure(0, weight=1)

        self._search_var = tk.StringVar()
        self._search_entry = tk.Entry(
            search_frame,
            textvariable=self._search_var,
            font=("Arial", 12),
            relief="solid",
            bd=1,
        )
        self._search_entry.insert(0, "Search orders…")
        self._search_entry.config(fg="gray")
        self._search_entry.bind("<FocusIn>",  self._search_focus_in)
        self._search_entry.bind("<FocusOut>", self._search_focus_out)
        self._search_entry.bind("<KeyRelease>", self._on_search_key)
        self._search_entry.bind("<Return>",   self._on_enter)
        self._search_entry.bind("<Down>",     self._focus_results)
        self._search_entry.grid(row=0, column=0, sticky="ew", ipady=6)

        # ── Results tree ────────────────────────────────────────────────
        results_frame = tk.Frame(self)
        results_frame.grid(row=3, column=0, sticky="nsew", padx=8, pady=(0, 8))
        results_frame.columnconfigure(0, weight=1)
        results_frame.rowconfigure(0, weight=1)
        self.rowconfigure(3, weight=1)

        self._tree = ttk.Treeview(
            results_frame,
            columns=("type",),
            show="tree",
            selectmode="browse",
        )
        self._tree.column("#0",   width=300, stretch=True)
        self._tree.column("type", width=90,  stretch=False, anchor="e")

        scrollbar = ttk.Scrollbar(results_frame, orient="vertical", command=self._tree.yview)
        self._tree.configure(yscrollcommand=scrollbar.set)

        self._tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")

        self._tree.bind("<Double-1>", self._on_activate)
        self._tree.bind("<Return>",   self._on_activate)

        # Style group headers
        self._tree.tag_configure("group",
            background=BG_GROUP_HDR, foreground=FG_GROUP_HDR, font=("Arial", 9, "bold"))
        self._tree.tag_configure("item",
            background="white", foreground=FG_ITEM, font=("Arial", 9))

        # ── Status bar ──────────────────────────────────────────────────
        self._status_var = tk.StringVar(value="Ready")
        tk.Label(
            self,
            textvariable=self._status_var,
            font=("Arial", 8),
            fg="gray",
            bg=BG_MAIN,
            anchor="w",
            padx=8,
        ).grid(row=4, column=0, sticky="ew")

    # ------------------------------------------------------------------
    # Patient detection & polling
    # ------------------------------------------------------------------

    def _poll_patient(self):
        detected_name = get_active_cprs_patient()
        if detected_name:
            self._resolve_patient_async(detected_name)
        else:
            if self._patient_dfn is None:
                self._patient_var.set("No patient detected — search below")
                self._pt_search_frame.grid()
        self.after(PATIENT_POLL_MS, self._poll_patient)

    def _resolve_patient_async(self, name: str):
        def _work():
            result = resolve_patient_dfn(self.session, name)
            if result:
                dfn, full_name = result
                self.after(0, lambda: self._set_patient(dfn, full_name))
        threading.Thread(target=_work, daemon=True).start()

    def _set_patient(self, dfn: str, name: str):
        if dfn == self._patient_dfn:
            return
        self._patient_dfn = dfn
        self._patient_name = name
        self._patient_var.set(f"Patient: {name}")
        self._pt_search_frame.grid_remove()
        self._status_var.set(f"Patient set: {name}")

    def _manual_refresh_patient(self):
        self._patient_dfn = None
        self._patient_name = None
        self._patient_var.set("Refreshing…")
        self._poll_patient()

    def _pt_entry_focus_in(self, _event):
        if self._pt_search_entry.get() == "Type patient name to search...":
            self._pt_search_entry.delete(0, "end")
            self._pt_search_entry.config(fg="black")

    def _pt_entry_focus_out(self, _event):
        if not self._pt_search_entry.get():
            self._pt_search_entry.insert(0, "Type patient name to search...")
            self._pt_search_entry.config(fg="gray")

    def _on_patient_search(self, _event=None):
        query = self._pt_search_var.get().strip()
        if not query or query == "Type patient name to search...":
            return
        self._status_var.set("Searching patients…")

        def _work():
            results = search_patients(self.session, query)
            self.after(0, lambda: self._show_patient_picker(results))

        threading.Thread(target=_work, daemon=True).start()

    def _show_patient_picker(self, results: list[tuple[str, str]]):
        if not results:
            messagebox.showinfo("Patient Search", "No patients found.", parent=self)
            return
        if len(results) == 1:
            self._set_patient(*results[0])
            return

        picker = tk.Toplevel(self)
        picker.title("Select Patient")
        picker.grab_set()
        picker.resizable(False, False)

        lb = tk.Listbox(picker, width=50, height=min(len(results), 12), font=("Arial", 9))
        lb.pack(padx=10, pady=10)
        for dfn, name in results:
            lb.insert("end", name)

        def _pick(_event=None):
            sel = lb.curselection()
            if sel:
                self._set_patient(*results[sel[0]])
            picker.destroy()

        lb.bind("<Double-1>", _pick)
        lb.bind("<Return>",   _pick)
        tk.Button(picker, text="Select", command=_pick).pack(pady=(0, 8))

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    def _search_focus_in(self, _event):
        if self._search_entry.get() == "Search orders…":
            self._search_entry.delete(0, "end")
            self._search_entry.config(fg="black")

    def _search_focus_out(self, _event):
        if not self._search_entry.get():
            self._search_entry.insert(0, "Search orders…")
            self._search_entry.config(fg="gray")

    def _on_search_key(self, _event):
        if self._search_after_id:
            self.after_cancel(self._search_after_id)
        self._search_after_id = self.after(SEARCH_DELAY_MS, self._run_search)

    def _run_search(self):
        query = self._search_var.get().strip()
        if query == "Search orders…":
            query = ""
        self._populate_results(query)

    def _populate_results(self, query: str):
        tree = self._tree
        tree.delete(*tree.get_children())
        self._results = []

        if not query:
            self._status_var.set("Type to search orders")
            return

        grouped = self.index.by_type(query, limit=80)
        if not grouped:
            self._status_var.set("No matches found")
            return

        # Preferred display order
        type_order = ["Medications", "Labs", "Radiology", "Consults", "Procedures", "Other"]
        all_types = type_order + [t for t in grouped if t not in type_order]

        for order_type in all_types:
            if order_type not in grouped:
                continue
            items = grouped[order_type]
            group_id = tree.insert("", "end", text=f"  {order_type}", tags=("group",), open=True)
            for item in items:
                tree.insert(group_id, "end", text=f"    {item.name}", tags=("item",),
                            values=(item.order_type,))
                self._results.append(item)

        count = sum(len(v) for v in grouped.values())
        self._status_var.set(f"{count} result{'s' if count != 1 else ''} for '{query}'")

    # ------------------------------------------------------------------
    # Activation
    # ------------------------------------------------------------------

    def _focus_results(self, _event):
        children = self._tree.get_children()
        if children:
            self._tree.focus_set()
            # Focus first item child (skip group headers)
            for child in children:
                sub = self._tree.get_children(child)
                if sub:
                    self._tree.selection_set(sub[0])
                    self._tree.focus(sub[0])
                    break

    def _on_enter(self, _event):
        query = self._search_var.get().strip()
        if query and query != "Search orders…":
            self._run_search()
            self._focus_results(None)

    def _on_activate(self, _event):
        sel = self._tree.selection()
        if not sel:
            return
        item_id = sel[0]
        if "group" in self._tree.item(item_id, "tags"):
            return  # clicked a group header

        # Find the matching OrderableItem
        item_text = self._tree.item(item_id, "text").strip()
        matched: Optional[OrderableItem] = None
        for result in self._results:
            if result.name == item_text:
                matched = result
                break

        if not matched:
            return

        if not self._patient_dfn:
            messagebox.showwarning(
                "No Patient Selected",
                "Please select a patient before placing an order.\n"
                "Either open CPRS with a patient or use the patient search above.",
                parent=self,
            )
            return

        OrderDialog(
            parent=self,
            session=self.session,
            item=matched,
            patient_dfn=self._patient_dfn,
            on_order_placed=self._on_order_placed_callback,
        )

    def _on_order_placed_callback(self, payload: dict):
        self._status_var.set(f"Order placed for {self._patient_name}")
