"""Native desktop form-review window. Launch: python desktop.py.

Tk owns widgets and dialogs; one serial background thread owns domain commands.
There is no webview, browser, HTTP listener, account or network dependency.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import queue
import sys
import threading
import uuid
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import tkinter.font as tkfont

from PIL import Image, ImageTk

from branding import COPYRIGHT_NOTICE, PRODUCT_NAME
from desktop_model import DesktopSession, InputError, Cancelled
import local_model
import pipeline
import review_log
import redcap_setup
import walkthrough
from extraction_profiles import is_patient_profile
from server import ROOT, validate_values, strict_json_loads
from form_types import normalized_drag, percentage_region, validate_region
from preview_viewport import PreviewViewport
from camera_capture import camera_supported


# Readers that ask for a human look even when they return a value.
# Palette: quiet greys, one blue accent, amber and red only for answers that need a look.
BG, SURFACE, BORDER, HOVER = "#f5f6f8", "#ffffff", "#e3e6eb", "#eef1f5"
TEXT, MUTED = "#1d2633", "#6b7585"
ACCENT, ACCENT_DARK, ACCENT_SOFT = "#2f6fed", "#2459c7", "#e6eefe"
OUTLINE, OUTLINE_MUTED = "#7fa3ee", "#d3def6"  # thin blue edge so every button's boundary is visible
ERROR, WARN_SOFT, ERROR_SOFT, OK = "#b42318", "#fff4dd", "#fdeceb", "#2e7d4f"
ANSWER_FILTERS = ("All answers", "Needs a look", "Not yet confirmed")
# OCR can misread handwritten words into confident-looking answers, so answers read as text from a
# scan are never bulk-confirmed. Ticks and pen circles found by shape detection are confirmable.


class DesktopApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.session = DesktopSession()
        self.session.use_pace_auto_profile()
        self.snapshot = self.session.snapshot()
        self.design_draft = None
        self.design_selected = None
        self.design_tool = None
        self.design_start = None
        self.design_drag_item = None
        self.display_size = None
        self._draft_after = None
        self._draft_unsent = False
        self._choices_error = False
        self.commands = queue.Queue(maxsize=1)
        self.events = queue.Queue()
        self.busy = False
        self.closing = False
        self._after_busy = None
        self._callback = None
        self._operation_id = 0
        self.selected_record = None
        self.selected_field = None
        self.page = 1
        self.photo = None
        self.viewport = PreviewViewport()
        self._preview_key = None
        self._resize_after = None
        self._rendering = False
        self.editor_dirty = False
        self.review_values = {}
        self.review_confirmed = set()
        self.mappings = {}
        self.mapping_dirty = False
        self.preview_offset = 0
        self.catalog_window = None
        self.catalog_selected = None
        self.bundle_dialog = None
        self.patient_groups_dialog = None
        self.pace_redraw_target = None
        self.drag_field = None
        self._disabled_states = []
        self.advanced_var = tk.BooleanVar(value=False)
        self.task_hint = tk.StringVar(value="Add PDFs, check the patient groups, then confirm each answer before export.")
        self.status = tk.StringVar(value="Add one or several PDFs. PACE forms and patient stickers are recognized locally.")
        self.value_var = tk.StringVar()
        self.confirm_var = tk.BooleanVar()
        self.reviewer_var = tk.StringVar()
        self.field_title = tk.StringVar(value="Select a field")
        self.field_detail = tk.StringVar(value="Confirm every answer against its source, including optional blanks.")
        self.record_title = tk.StringVar(value="Source document")
        self.record_context = tk.StringVar()
        self.mode_label = tk.StringVar(value="LOCAL DESKTOP\nCreate your own extraction type")
        self.type_name = tk.StringVar()
        self.design_name = tk.StringVar()
        self.design_label = tk.StringVar()
        self.design_kind = tk.StringVar(value="text")
        self.design_required = tk.BooleanVar()
        self.design_identifier = tk.BooleanVar()
        self.design_choices = tk.StringVar()
        self.design_help = tk.StringVar(value="Draw a field around its answer area. Select a field to rename or redraw it.")
        self.export_help = tk.StringVar(value="XLSX retains supported blank-template layout. CSV contains values only. Exports include approved records.")
        self.page_label = tk.StringVar(value="No document selected")
        self.queue_label = tk.StringVar(value="0 documents")
        self.mapping_label = tk.StringVar(value="No spreadsheet template")
        self.mapping_errors = tk.StringVar(value="Import a blank spreadsheet or use your categories as columns.")
        self.mapping_choice = tk.StringVar(value="Unassigned")
        self.example_value = tk.StringVar(value="")
        self.mapping_column = tk.StringVar(value="Select a destination column")
        self.source_issues = tk.StringVar()
        self.answer_filter = tk.StringVar(value=ANSWER_FILTERS[0])
        self.answer_summary = tk.StringVar()
        self.sheet_var = tk.StringVar()
        self.header_var = tk.StringVar(value="1")
        self.catalog_query = tk.StringVar()
        self.catalog_instrument = tk.StringVar(value="All instruments")
        self.catalog_count = tk.StringVar()
        self.catalog_details = tk.StringVar()
        self.destination_query = tk.StringVar()
        self.destination_filter = tk.StringVar(value="All columns")
        self.preview_range = tk.StringVar(value="No destination columns")
        # Set by main() at launch; None keeps tests and verification runs away from saved REDCap files.
        self.settings_dir = None
        self.redcap_dialog = None
        self.capture_window = None
        self._capture_queue = []
        self._capture_draft_tried = False
        self.camera_available = camera_supported()
        if self.camera_available:
            # Remove camera folders a crashed run may have left behind.
            from private_files import sweep_in_background
            sweep_in_background()
        self._setup_style()
        self._build()
        self._build_menu()
        root.protocol("WM_DELETE_WINDOW", self.request_close)
        if root.tk.call("tk", "windowingsystem") == "aqua":
            root.createcommand("::tk::mac::Quit", self.request_close)
        root.bind("<Command-o>" if os.name != "nt" else "<Control-o>", lambda e: self.open_project())
        root.bind("<Command-s>" if os.name != "nt" else "<Control-s>", lambda e: self.save_project())
        self.thread = threading.Thread(target=self._domain_loop, name="FormbridgeDomain", daemon=True)
        self.thread.start()
        root.after(60, self._poll)
        self._render(self.snapshot)

    def _setup_style(self):
        self.root.title(f"{PRODUCT_NAME} — Local form review")
        self.root.geometry("1320x850")
        self.root.minsize(1024, 700)
        self.root.configure(background=BG)
        self.style = ttk.Style()
        # A flat theme looks the same on macOS and Windows and lets buttons carry colour.
        self.style.theme_use("clam")
        families = set(tkfont.families(self.root))
        font = next((name for name in ("SF Pro Text", "Segoe UI", "Helvetica Neue", "Helvetica") if name in families), "TkDefaultFont")
        # Named fonts, not "*Font": an option-database font would override every ttk style's font.
        for name, size in (("TkDefaultFont", 12), ("TkTextFont", 12), ("TkMenuFont", 12), ("TkHeadingFont", 11), ("TkCaptionFont", 12)):
            try:
                tkfont.nametofont(name, root=self.root).configure(family=font, size=size)
            except tk.TclError:
                pass
        self.root.option_add("*Text.Font", "TkDefaultFont")
        self.root.option_add("*Listbox.Font", "TkDefaultFont")
        self.root.option_add("*TCombobox*Listbox.background", SURFACE)
        self.root.option_add("*TCombobox*Listbox.selectBackground", ACCENT_SOFT)
        self.root.option_add("*TCombobox*Listbox.selectForeground", TEXT)
        style = self.style
        style.configure(".", background=BG, foreground=TEXT, font=(font, 12), bordercolor=BORDER, lightcolor=BG, darkcolor=BG,
                        troughcolor=BG, focuscolor=ACCENT, selectbackground=ACCENT_SOFT, selectforeground=TEXT,
                        insertcolor=TEXT, relief="flat")
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=TEXT)
        style.configure("Title.TLabel", font=(font, 17, "bold"), foreground=TEXT)
        style.configure("Heading.TLabel", font=(font, 13, "bold"))
        style.configure("Small.TLabel", foreground=MUTED, font=(font, 11))
        style.configure("Error.TLabel", foreground=ERROR, font=(font, 11))
        style.configure("Summary.TLabel", foreground=TEXT, font=(font, 11, "bold"))
        style.configure("TButton", background=SURFACE, foreground=TEXT, bordercolor=OUTLINE, lightcolor=SURFACE, darkcolor=SURFACE,
                        padding=(12, 6), relief="solid", borderwidth=1, focusthickness=0, anchor="center")
        # The clam theme draws no border at all for flat buttons; "solid" gives the 1px outline in bordercolor.
        style.map("TButton", relief=[("pressed", "solid"), ("active", "solid")], background=[("disabled", BG), ("pressed", "#e9ecf0"), ("active", HOVER)],
                  foreground=[("disabled", "#a3abb7")], bordercolor=[("disabled", OUTLINE_MUTED), ("focus", ACCENT), ("active", ACCENT)],
                  lightcolor=[("pressed", "#e9ecf0"), ("active", HOVER)], darkcolor=[("pressed", "#e9ecf0"), ("active", HOVER)])
        style.configure("Compact.TButton", padding=(9, 4))
        style.configure("Accent.TButton", background=ACCENT, foreground="white", bordercolor=ACCENT, lightcolor=ACCENT, darkcolor=ACCENT,
                        font=(font, 12, "bold"), padding=(14, 6))
        style.map("Accent.TButton", background=[("disabled", "#b8cbf6"), ("pressed", ACCENT_DARK), ("active", ACCENT_DARK)],
                  foreground=[("disabled", "white")], bordercolor=[("disabled", "#b8cbf6"), ("active", ACCENT_DARK)],
                  lightcolor=[("disabled", "#b8cbf6"), ("active", ACCENT_DARK)], darkcolor=[("disabled", "#b8cbf6"), ("active", ACCENT_DARK)])
        style.configure("Icon.TButton", relief="solid", borderwidth=1, background=SURFACE, bordercolor=OUTLINE, lightcolor=SURFACE, darkcolor=SURFACE, padding=(7, 2), font=(font, 14))
        style.map("Icon.TButton", background=[("pressed", "#e3e7ec"), ("active", HOVER)], bordercolor=[("disabled", OUTLINE_MUTED), ("active", ACCENT)],
                  lightcolor=[("active", HOVER)], darkcolor=[("active", HOVER)], foreground=[("disabled", "#a3abb7")])
        style.configure("TMenubutton", relief="solid", borderwidth=1, background=SURFACE, bordercolor=OUTLINE, lightcolor=SURFACE, darkcolor=SURFACE, padding=(10, 5), arrowcolor=MUTED)
        style.map("TMenubutton", background=[("active", HOVER)])
        for name in ("TEntry", "TCombobox", "TSpinbox"):
            style.configure(name, fieldbackground=SURFACE, background=SURFACE, bordercolor=BORDER, lightcolor=SURFACE, darkcolor=SURFACE,
                            padding=(7, 5), arrowcolor=MUTED, arrowsize=12)
            style.map(name, bordercolor=[("focus", ACCENT)], lightcolor=[("focus", ACCENT)], fieldbackground=[("readonly", SURFACE), ("disabled", BG)],
                      selectbackground=[("readonly", SURFACE)], selectforeground=[("readonly", TEXT)])
        style.configure("TCheckbutton", background=BG, indicatorbackground=SURFACE, indicatorforeground=ACCENT, indicatormargin=(0, 0, 6, 0),
                        bordercolor=BORDER, focusthickness=0)
        style.map("TCheckbutton", background=[("active", BG)], indicatorbackground=[("selected", SURFACE), ("active", HOVER)])
        style.configure("Treeview", background=SURFACE, fieldbackground=SURFACE, foreground=TEXT, bordercolor=BORDER,
                        lightcolor=SURFACE, darkcolor=SURFACE, rowheight=31, font=(font, 11), borderwidth=0)
        style.map("Treeview", background=[("selected", ACCENT_SOFT)], foreground=[("selected", TEXT)])
        style.configure("StagingQueue.Treeview", rowheight=48)
        style.configure("Answers.Treeview", rowheight=26, font=(font, 11))
        style.configure("Treeview.Heading", background=SURFACE, foreground=MUTED, font=(font, 10, "bold"), relief="flat",
                        bordercolor=BORDER, lightcolor=SURFACE, darkcolor=SURFACE, padding=(6, 5))
        style.map("Treeview.Heading", background=[("active", SURFACE)])
        style.configure("TNotebook", background=BG, bordercolor=BG, lightcolor=BG, darkcolor=BG, tabmargins=(0, 0, 0, 0), padding=0)
        style.configure("TNotebook.Tab", background=BG, foreground=MUTED, bordercolor=BG, lightcolor=BG, darkcolor=BG,
                        padding=(16, 7), font=(font, 12, "bold"))
        style.map("TNotebook.Tab", background=[("selected", SURFACE), ("active", HOVER)], foreground=[("selected", TEXT)],
                  bordercolor=[("selected", BORDER)], lightcolor=[("selected", SURFACE)], expand=[("selected", (0, 0, 0, 0))])
        style.configure("TPanedwindow", background=BG)
        style.configure("Sash", sashthickness=8, gripcount=0, background=BG, lightcolor=BG, bordercolor=BG)
        style.configure("TSeparator", background=BORDER)
        style.configure("TProgressbar", background=ACCENT, troughcolor="#e3e7ec", bordercolor="#e3e7ec", lightcolor=ACCENT, darkcolor=ACCENT, thickness=4)
        # Slim scrollbars: a thumb in a quiet trough, no arrow buttons.
        for orient, sticky in (("Vertical", "ns"), ("Horizontal", "ew")):
            style.layout(f"{orient}.TScrollbar", [(f"{orient}.Scrollbar.trough", {"sticky": sticky, "children": [
                (f"{orient}.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
            style.configure(f"{orient}.TScrollbar", troughcolor=BG, background="#cdd3dc", bordercolor=BG, lightcolor="#cdd3dc",
                            darkcolor="#cdd3dc", gripcount=0, arrowsize=9, width=9)
            style.map(f"{orient}.TScrollbar", background=[("active", "#aeb6c2")])
        walkthrough.style(style, font, (SURFACE, TEXT, MUTED, ACCENT), background=BG)

    @staticmethod
    def _tree(parent, columns, headings, widths, height=8):
        frame = ttk.Frame(parent)
        tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse", height=height)
        vertical = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        for name, title, width in zip(columns, headings, widths):
            tree.heading(name, text=title)
            tree.column(name, width=width, minwidth=65, stretch=True)
        return frame, tree

    def _build(self):
        shell = ttk.Frame(self.root, padding=(18, 12, 18, 8))
        shell.pack(fill="both", expand=True)
        shell.columnconfigure(0, weight=1)
        shell.rowconfigure(2, weight=1)
        header = ttk.Frame(shell)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        header.columnconfigure(1, weight=1)
        brand = ttk.Frame(header)
        brand.grid(row=0, column=0, sticky="w")
        ttk.Label(brand, text=PRODUCT_NAME, style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(header, textvariable=self.mode_label, style="Small.TLabel", width=1).grid(row=0, column=1, sticky="ew", padx=20)
        self.project_label = ttk.Label(header, text="Unsaved project", style="Small.TLabel")
        self.project_label.grid(row=0, column=2, sticky="e", padx=(0, 14))
        top = ttk.Frame(header)
        top.grid(row=0, column=3, sticky="e")
        self.layouts_button = ttk.Menubutton(top, text="Layouts")
        self.layouts_button.grid(row=0, column=0, padx=(0, 6))
        self.setup_fields_button = ttk.Button(top, text="Set up fields…", command=self.start_design)
        self.setup_fields_button.grid(row=0, column=1, padx=(0, 6))
        self.check_groups_button = ttk.Button(top, text="Check patient groups…", command=self.show_pace_groups)
        self.check_groups_button.grid(row=0, column=2, padx=(0, 6))
        self.camera_button = ttk.Button(top, text="Capture from camera", command=self.capture_from_camera)
        self.camera_button.grid(row=0, column=3, padx=(0, 6))
        self.add_documents_button = ttk.Button(top, text="Add documents", style="Accent.TButton", command=self.import_forms)
        self.add_documents_button.grid(row=0, column=4)
        layouts_menu = tk.Menu(self.layouts_button, tearoff=False)
        layouts_menu.add_command(label="Load form layout…", command=self.load_pace_loadout)
        layouts_menu.add_command(label="Save form layout…", command=self.save_pace_loadout)
        self.layouts_button.configure(menu=layouts_menu)
        self.notebook = ttk.Notebook(shell)
        self.notebook.grid(row=2, column=0, sticky="nsew")
        review_tab = ttk.Frame(self.notebook, padding=(4, 12, 4, 4))
        spreadsheet_tab = ttk.Frame(self.notebook, padding=(4, 12, 4, 4))
        self.notebook.add(review_tab, text="Review")
        self.notebook.add(spreadsheet_tab, text="Export")
        self.notebook.bind("<<NotebookTabChanged>>", self._refresh_presentation)
        self._build_review(review_tab)
        self._build_spreadsheet(spreadsheet_tab)
        footer = ttk.Frame(shell)
        footer.grid(row=3, column=0, sticky="ew", pady=(9, 0))
        footer.columnconfigure(1, weight=1)
        self.progress = ttk.Progressbar(footer, mode="indeterminate", length=110)
        self.progress.grid(row=0, column=0, padx=(0, 10))
        self.progress.grid_remove()
        ttk.Label(footer, textvariable=self.status, style="Small.TLabel").grid(row=0, column=1, sticky="ew")
        self.cancel_button = ttk.Button(footer, text="Cancel", style="Compact.TButton", command=self.cancel_processing, state="disabled")
        self.cancel_button.grid(row=0, column=2)

    def _messages(self, parent, variable, height=2):
        frame = ttk.Frame(parent)
        text = tk.Text(frame, height=height, width=1, wrap="word", relief="flat",
                       background=BG, foreground="#8a5300", state="disabled")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        text.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        def refresh(*_):
            text.configure(state="normal")
            text.delete("1.0", "end")
            text.insert("1.0", variable.get())
            text.configure(state="disabled")
        variable.trace_add("write", refresh)
        refresh()
        return frame

    @staticmethod
    def _constrain_panes(panes, left, center, right):
        width = panes.winfo_width()
        if width < left + center + right + 10:
            return
        first = min(max(panes.sashpos(0), left), width - center - right - 10)
        second = min(max(panes.sashpos(1), first + center + 5), width - right - 5)
        panes.sashpos(0, first)
        panes.sashpos(1, second)

    def _build_review(self, parent):
        panes = ttk.Panedwindow(parent, orient="horizontal")
        panes.pack(fill="both", expand=True)
        left, center, right = (ttk.Frame(panes, padding=(4, 4)) for _ in range(3))
        self.review_left, self.review_center, self.review_right = left, center, right
        panes.add(left, weight=0)
        panes.add(center, weight=1)
        panes.add(right, weight=0)
        positioned = False
        def position_panes(_event):
            nonlocal positioned
            if not positioned and panes.winfo_width() >= 860:
                positioned = True
                panes.sashpos(0, 190)
                panes.sashpos(1, panes.winfo_width() - 360)
            self._constrain_panes(panes, 150, 300, 290)
        panes.bind("<Configure>", position_panes)
        for pane in (left, center, right):
            pane.columnconfigure(0, weight=1)
        left.rowconfigure(2, weight=1)
        center.rowconfigure(3, weight=1)
        right.rowconfigure(2, weight=1)
        self.queue_heading = ttk.Label(left, text="Patient queue", style="Heading.TLabel")
        self.queue_heading.grid(row=0, column=0, sticky="w", pady=(0, 5))
        ttk.Label(left, textvariable=self.queue_label, style="Small.TLabel").grid(row=1, column=0, sticky="w", pady=(0, 8))
        frame, self.queue_tree = self._tree(left, ("document", "state"), ("Document", "Review"), (116, 54), 1)
        frame.grid(row=2, column=0, sticky="nsew")
        self.queue_tree.bind("<<TreeviewSelect>>", self._queue_selected)
        self.remove_document_button = ttk.Button(left, text="Remove selected", command=self.remove_document)
        self.remove_document_button.grid(row=3, column=0, sticky="w", pady=(8, 0))
        task_hint = ttk.Label(left, textvariable=self.task_hint, style="Small.TLabel", width=1)
        task_hint.grid(row=4, column=0, sticky="ew", pady=(8, 0))
        task_hint.bind("<Configure>", lambda event: task_hint.configure(wraplength=max(130, event.width)))
        source_header = ttk.Frame(center)
        source_header.grid(row=0, column=0, sticky="ew", pady=(0, 5))
        source_header.columnconfigure(0, weight=1)
        title = ttk.Label(source_header, textvariable=self.record_title, style="Heading.TLabel", width=1)
        title.grid(row=0, column=0, sticky="ew", pady=(0, 5))
        title.bind("<Configure>", lambda event: title.configure(wraplength=max(180, event.width)))
        self.bundle_sources_button = ttk.Button(source_header, text="Bundle sources…", command=self.show_bundle_sources)
        self.bundle_sources_button.grid(row=0, column=1, padx=(6, 0))
        self.record_context_label = ttk.Label(center, textvariable=self.record_context, style="Small.TLabel", width=1)
        self.record_context_label.grid(row=1, column=0, sticky="ew", pady=(0, 5))
        self.record_context_label.bind("<Configure>", lambda event: self.record_context_label.configure(wraplength=max(180, event.width)))
        tools = self.source_tools = ttk.Frame(center)
        # Right inset matches the page scrollbar so the toolbar ends where the page does.
        tools.grid(row=2, column=0, sticky="ew", pady=(0, 7), padx=(0, 10))
        tools.columnconfigure(2, weight=1)
        ttk.Button(tools, text="‹", width=2, style="Icon.TButton", command=lambda: self.change_page(-1)).grid(row=0, column=0, padx=(0, 4))
        ttk.Button(tools, text="›", width=2, style="Icon.TButton", command=lambda: self.change_page(1)).grid(row=0, column=1)
        ttk.Label(tools, textvariable=self.page_label, style="Small.TLabel").grid(row=0, column=2, sticky="w", padx=6)
        view_tools = ttk.Frame(tools)
        view_tools.grid(row=0, column=3, sticky="e")
        self.zoom_out_button = ttk.Button(view_tools, text="−", width=2, style="Icon.TButton", command=lambda: self.change_zoom(.8))
        self.zoom_out_button.grid(row=0, column=0, padx=(0, 4))
        self.zoom_in_button = ttk.Button(view_tools, text="＋", width=2, style="Icon.TButton", command=lambda: self.change_zoom(1.25))
        self.zoom_in_button.grid(row=0, column=1, padx=(0, 4))
        ttk.Button(view_tools, text="Fit", style="Icon.TButton", command=self.fit_page).grid(row=0, column=2, padx=(0, 4))
        self.larger_view_button = ttk.Button(view_tools, text="⤢", width=2, style="Icon.TButton", command=self.enlarge_source)
        self.larger_view_button.grid(row=0, column=3)
        self.preview_frame = ttk.Frame(center)
        self.preview_frame.grid(row=3, column=0, sticky="nsew")
        self.canvas = tk.Canvas(self.preview_frame, width=1, height=1, background="#e9ecf0", highlightthickness=0)
        yscroll = self.page_yscroll = ttk.Scrollbar(self.preview_frame, orient="vertical", command=self.canvas.yview)
        xscroll = self.page_xscroll = ttk.Scrollbar(self.preview_frame, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        self.preview_frame.rowconfigure(0, weight=1)
        self.preview_frame.columnconfigure(0, weight=1)
        self.canvas.bind("<Configure>", self._preview_resize)
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.canvas.bind("<Button-4>", self._wheel)
        self.canvas.bind("<Button-5>", self._wheel)
        self.canvas.bind("<Double-Button-1>", self._preview_double_click)
        self.canvas.bind("<Enter>", self._preview_hint)
        self.canvas.bind("<ButtonPress-1>", self._mask_start)
        self.canvas.bind("<B1-Motion>", self._mask_motion)
        self.canvas.bind("<ButtonRelease-1>", self._mask_end)
        self.source_text = tk.Text(self.preview_frame, width=1, height=1, wrap="word", background="white", foreground=TEXT, padx=18, pady=18, relief="flat", state="disabled", yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        self._messages(center, self.source_issues).grid(row=4, column=0, sticky="ew", pady=(8, 0))
        review_header = ttk.Frame(right)
        review_header.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        review_header.columnconfigure(1, weight=1)
        self.review_heading = ttk.Label(review_header, text="Answers", style="Heading.TLabel")
        self.review_heading.grid(row=0, column=0, sticky="w")
        self.check_patient_button = ttk.Button(review_header, text="Check patient group", style="Compact.TButton", command=self.check_pace_identity)
        self.check_patient_button.grid(row=0, column=1, sticky="e", padx=(4, 0))
        triage = self.review_triage = ttk.Frame(right)
        triage.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        triage.columnconfigure(0, weight=1)
        ttk.Label(triage, textvariable=self.answer_summary, style="Summary.TLabel", width=1).grid(row=0, column=0, columnspan=2, sticky="ew")
        self.answer_filter_box = ttk.Combobox(triage, textvariable=self.answer_filter, values=ANSWER_FILTERS, state="readonly", width=16)
        self.answer_filter_box.grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.answer_filter_box.bind("<<ComboboxSelected>>", lambda _e: self._with_draft(self._render_fields))
        self.confirm_matched_button = ttk.Button(triage, text="Confirm matched answers", style="Accent.TButton", command=self.confirm_matched)
        self.confirm_matched_button.grid(row=1, column=1, sticky="e", pady=(4, 0), padx=(6, 0))
        frame, self.field_tree = self._tree(right, ("field", "value", "flag", "check"), ("FIELD", "ANSWER", "FLAG", "✓"), (136, 98, 64, 28), 1)
        self.field_tree.configure(style="Answers.Treeview")
        self.field_tree.column("check", width=28, minwidth=28, stretch=False, anchor="center")
        self.field_tree.column("flag", width=64, minwidth=56, stretch=False)
        self.field_tree.tag_configure("attention", background=WARN_SOFT)
        self.field_tree.tag_configure("invalid", background=ERROR_SOFT, foreground=ERROR)
        self.field_tree.tag_configure("confirmed", foreground=OK)
        self.review_field_frame = frame
        frame.grid(row=2, column=0, sticky="nsew")
        self.field_tree.bind("<<TreeviewSelect>>", self._field_selected)
        self.field_tree.bind("<ButtonRelease-1>", self._answer_clicked)
        self.answer_menu = tk.Menu(self.field_tree, tearoff=False)
        self.answer_menu.add_command(label="Redraw answer area", command=self.redraw_pace_answer)
        self.answer_menu.add_command(label="Expand text answer…", command=self.expand_answer)
        self.answer_menu.add_command(label="Add PACE field…", command=self.show_study_fields)
        for sequence in ("<Button-2>", "<Button-3>", "<Control-Button-1>"):
            self.field_tree.bind(sequence, self._answer_context_menu)
        editor = self.review_editor = ttk.Frame(right)
        editor.grid(row=3, column=0, sticky="ew")
        field_title = ttk.Label(editor, textvariable=self.field_title, style="Heading.TLabel", width=1)
        field_title.pack(fill="x", pady=(6, 2))
        field_title.bind("<Configure>", lambda event: field_title.configure(wraplength=max(200, event.width)))
        self.entry = ttk.Entry(editor, textvariable=self.value_var)
        self.entry.pack(fill="x", pady=4)
        self.choice = ttk.Combobox(editor, textvariable=self.value_var, state="normal")
        self.value_var.trace_add("write", self._value_changed)
        self.entry.bind("<Return>", lambda e: self.save_review())
        self.choice.bind("<<ComboboxSelected>>", lambda e: None)
        detail_label = self.field_detail_label = ttk.Label(editor, textvariable=self.field_detail, style="Small.TLabel", width=1)
        detail_label.pack(fill="x", pady=(2, 4))
        detail_label.bind("<Configure>", lambda event: detail_label.configure(wraplength=max(240, event.width)))
        self.confirm_check = ttk.Checkbutton(editor, text="Confirmed against source", variable=self.confirm_var, command=self.confirm_field)
        self.confirm_check.pack(anchor="w", pady=2)
        review_actions = self.review_actions = ttk.Frame(editor)
        review_actions.pack(fill="x", pady=2)
        review_actions.columnconfigure(0, weight=1)
        self.redraw_answer_button = ttk.Button(review_actions, text="Redraw answer area", style="Compact.TButton", command=self.redraw_pace_answer)
        self.answer_tools_button = ttk.Menubutton(review_actions, text="Answer tools…")
        self.answer_tools_button.grid(row=0, column=2, sticky="ew", padx=(6, 0))
        answer_menu = tk.Menu(self.answer_tools_button, tearoff=False)
        answer_menu.add_command(label="Redraw answer area", command=self.redraw_pace_answer)
        answer_menu.add_command(label="Add PACE field…", command=self.show_study_fields)
        self.answer_tools_button.configure(menu=answer_menu)
        self.confirm_next_button = ttk.Button(review_actions, text="Confirm & next", style="Compact.TButton", command=self.confirm_and_next)
        self.confirm_next_button.configure(style="TButton")
        self.confirm_next_button.grid(row=0, column=0, sticky="ew")
        self.save_review_button = ttk.Button(review_actions, text="Save draft", command=self.save_review)
        self.save_review_button.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        self.expand_answer_button = ttk.Button(review_actions, text="Expand…", style="Compact.TButton", command=self.expand_answer)
        self.expand_answer_button.grid(row=0, column=1, padx=(6, 0))
        ttk.Separator(editor).pack(fill="x", pady=(8, 6))
        reviewer_row = ttk.Frame(editor)
        reviewer_row.pack(fill="x")
        ttk.Label(reviewer_row, text="Reviewer", style="Small.TLabel").pack(side="left", padx=(0, 6))
        self.reviewer_entry = ttk.Entry(reviewer_row, textvariable=self.reviewer_var, width=1)
        self.approve_button = ttk.Button(reviewer_row, text="Approve document", style="Accent.TButton", command=self.approve_record)
        self.approve_button.pack(side="right", padx=(6, 0))
        self.reviewer_entry.pack(side="left", fill="x", expand=True, pady=4)
        self.empty_design_hint = ttk.Label(right, text="Set up fields to name the answers you need. Draw their answer areas, then apply the type to begin review.", style="Small.TLabel", wraplength=310)
        self.empty_design_hint.grid(row=0, column=0, rowspan=4, sticky="nw", pady=(4, 0))
        self._build_designer(right)

    def _build_designer(self, parent):
        panel = self.design_panel = ttk.Frame(parent)
        panel.grid(row=0, column=0, rowspan=4, sticky="nsew")
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(1, weight=1)
        ttk.Label(panel, text="Design extraction type", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        viewport = ttk.Frame(panel)
        viewport.grid(row=1, column=0, sticky="nsew", pady=(6, 5))
        viewport.columnconfigure(0, weight=1)
        viewport.rowconfigure(0, weight=1)
        self.design_canvas = tk.Canvas(viewport, width=1, height=1, background=BG, highlightthickness=0)
        self.design_scrollbar = ttk.Scrollbar(viewport, orient="vertical", command=self.design_canvas.yview)
        self.design_canvas.configure(yscrollcommand=self.design_scrollbar.set, yscrollincrement=12)
        self.design_canvas.grid(row=0, column=0, sticky="nsew")
        self.design_scrollbar.grid(row=0, column=1, sticky="ns")
        form = self.design_form = ttk.Frame(self.design_canvas, padding=(0, 0, 4, 0))
        form.columnconfigure(0, weight=1)
        form.rowconfigure(1, minsize=140)
        self.design_form_window = self.design_canvas.create_window(0, 0, window=form, anchor="nw")
        form.bind("<Configure>", lambda _event: self.design_canvas.configure(scrollregion=self.design_canvas.bbox("all")))
        self.design_canvas.bind("<Configure>", lambda event: self.design_canvas.itemconfigure(self.design_form_window, width=event.width))
        name_row = ttk.Frame(form)
        name_row.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        name_row.columnconfigure(1, weight=1)
        ttk.Label(name_row, text="Type name", style="Small.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.type_name_entry = ttk.Entry(name_row, textvariable=self.type_name)
        self.type_name_entry.grid(row=0, column=1, sticky="ew")
        frame, self.mask_tree = self._tree(form, ("field", "page"), ("Your fields", "Page"), (205, 50), 4)
        frame.grid(row=1, column=0, sticky="nsew")
        self.mask_tree.bind("<<TreeviewSelect>>", self._mask_selected)
        tools = ttk.Frame(form)
        tools.grid(row=2, column=0, sticky="ew", pady=5)
        self.design_study_button = ttk.Button(form, text="Study fields…", command=self.show_study_fields)
        self.design_study_button.grid(row=5, column=0, sticky="ew", pady=(0, 5))
        self.advanced_mask_buttons = []
        for column, (label, action) in enumerate((("Draw field", lambda: self._set_mask_tool("new")),
                                                ("Redraw", lambda: self._set_mask_tool("redraw")), ("Delete", self.delete_mask))):
            tools.columnconfigure(column, weight=1)
            button = ttk.Button(tools, text=label, command=action, width=5, padding=(3, 5))
            button.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 3, 0))
            if column:
                self.advanced_mask_buttons.append(button)
            else:
                self.draw_field_button = button
        self.coordinates_button = ttk.Button(tools, text="Add mask by coordinates…", command=self.add_mask_coordinates)
        self.coordinates_button.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        settings = ttk.Frame(form)
        settings.grid(row=3, column=0, sticky="ew")
        settings.columnconfigure(1, weight=1)
        for row, (label, variable) in enumerate((("Field name", self.design_name), ("Label", self.design_label))):
            ttk.Label(settings, text=label, style="Small.TLabel").grid(row=row, column=0, sticky="w", padx=(0, 6), pady=3)
            entry = ttk.Entry(settings, textvariable=variable)
            entry.grid(row=row, column=1, sticky="ew", pady=3)
            if row == 0:
                self.design_name_entry = entry
        ttk.Label(settings, text="Value type", style="Small.TLabel").grid(row=2, column=0, sticky="w")
        ttk.Combobox(settings, textvariable=self.design_kind, values=("text", "integer", "number", "date", "choice"), state="readonly").grid(row=2, column=1, sticky="ew", pady=3)
        ttk.Checkbutton(settings, text="Required", variable=self.design_required).grid(row=3, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(settings, text="Use as record identifier (text)", variable=self.design_identifier).grid(row=4, column=0, columnspan=2, sticky="w")
        self.design_choices_label = ttk.Label(settings, text='Choice codes as JSON: {"1":"Yes","0":"No"}', style="Small.TLabel")
        self.design_choices_label.grid(row=5, column=0, columnspan=2, sticky="w", pady=(5, 0))
        self.design_choices_entry = ttk.Entry(settings, textvariable=self.design_choices)
        self.design_choices_entry.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(2, 4))
        help_label = ttk.Label(form, textvariable=self.design_help, style="Small.TLabel", width=1, wraplength=290)
        help_label.grid(row=4, column=0, sticky="ew", pady=6)
        help_label.bind("<Configure>", lambda event: help_label.configure(wraplength=max(120, event.width)))
        actions = ttk.Frame(panel)
        actions.grid(row=2, column=0, sticky="ew")
        self.design_apply_button = ttk.Button(actions, text="Apply type", command=self.apply_form_type)
        self.design_apply_button.pack(side="left", fill="x", expand=True)
        ttk.Button(actions, text="Discard draft", command=self.discard_design).pack(side="right", padx=(5, 0))
        def bind_inspector(widget):
            widget.bind("<FocusIn>", self._reveal_design_widget, add="+")
            if not isinstance(widget, (ttk.Treeview, ttk.Scrollbar)):
                widget.bind("<MouseWheel>", self._scroll_designer, add="+")
                widget.bind("<Button-4>", lambda _event: self._scroll_designer_units(-1), add="+")
                widget.bind("<Button-5>", lambda _event: self._scroll_designer_units(1), add="+")
            for child in widget.winfo_children():
                bind_inspector(child)
        bind_inspector(form)
        self.design_canvas.bind("<MouseWheel>", self._scroll_designer)
        for variable in (self.type_name, self.design_name, self.design_label, self.design_kind, self.design_required, self.design_identifier, self.design_choices):
            variable.trace_add("write", self._design_changed)

    def _scroll_designer_units(self, direction):
        self.design_canvas.yview_scroll(direction, "units")
        return "break"

    def _scroll_designer(self, event):
        return self._scroll_designer_units(-1 if event.delta > 0 else 1)

    def _reveal_design_widget(self, event):
        canvas, widget = self.design_canvas, event.widget
        if not canvas.winfo_ismapped() or not widget.winfo_ismapped():
            return
        top = widget.winfo_rooty() - self.design_form.winfo_rooty()
        bottom = top + widget.winfo_height()
        visible_top = canvas.canvasy(0)
        visible_bottom = visible_top + canvas.winfo_height()
        if top < visible_top or bottom > visible_bottom:
            target = top - 12 if top < visible_top else bottom - canvas.winfo_height() + 12
            canvas.yview_moveto(max(0, target) / max(1, self.design_form.winfo_height()))

    def _design_changed(self, *_):
        if self._rendering or self.design_draft is None:
            return
        self._show_choice_settings()
        self.design_draft["name"] = self.type_name.get()
        field = next((f for f in self.design_draft["fields"] if f["id"] == self.design_selected), None)
        if field:
            field.update(name=self.design_name.get(), label=self.design_label.get(),
                         type=self.design_kind.get(), required=self.design_required.get())
            if self.design_identifier.get():
                self.design_draft["identifierField"] = field["id"]
            elif self.design_draft["identifierField"] == field["id"]:
                self.design_draft["identifierField"] = None
            if field["type"] == "choice":
                choices = {}
                raw_choices = self.design_choices.get().strip()
                try:
                    if raw_choices.startswith("{"):
                        choices = strict_json_loads(raw_choices)
                        if not isinstance(choices, dict) or any(not isinstance(code, str) or not isinstance(label, str) for code, label in choices.items()):
                            raise ValueError
                    else:
                        for item in raw_choices.split(";"):
                            if not item.strip():
                                continue
                            code, separator, label = item.partition("=")
                            if not separator or code.strip() in choices:
                                raise ValueError
                            choices[code.strip()] = label.strip()
                except (ValueError, InputError):
                    self.design_help.set("Choices need a JSON object of unique codes and labels, or code=label pairs separated by semicolons.")
                    self._choices_error = True
                    self._draft_unsent = True
                    return
                field["choices"] = choices
            else:
                field.pop("choices", None)
            if field["type"] != "date":
                field.pop("sourceDateFormat", None)
        self._choices_error = False
        self._draft_unsent = True

    def _persist_design(self, callback=None):
        self._draft_after = None
        if self._choices_error:
            self.design_help.set("Finish the choice codes as a JSON object or code=label pairs, or discard this draft.")
            self.status.set("Finish the choice codes before continuing.")
            return
        if not self._draft_unsent or self.design_draft is None:
            if callback:
                callback()
            return
        if self.busy or self.design_start is not None:
            self._draft_after = self.root.after(150, lambda: self._persist_design(callback))
            return
        draft = copy.deepcopy(self.design_draft)
        self._draft_unsent = False
        self._choices_error = False
        self._submit("Saving extraction-type draft", lambda: self.session.replace_draft(draft), lambda _: callback() if callback else None)

    def _show_mask(self):
        field = next((f for f in (self.design_draft or {}).get("fields", []) if f["id"] == self.design_selected), {})
        before = self._rendering
        self._rendering = True
        self.design_name.set(field.get("name", ""))
        self.design_label.set(field.get("label", ""))
        self.design_kind.set(field.get("type", "text"))
        self.design_required.set(field.get("required", False))
        self.design_identifier.set(bool(field) and self.design_draft["identifierField"] == field["id"])
        self.design_choices.set(json.dumps(field.get("choices", {}), ensure_ascii=False))
        self._show_choice_settings()
        self._rendering = before
        if field and "region" not in field:
            self.design_help.set("This selected field still needs an answer mask. Use Redraw or Add mask by coordinates.")

    def _show_choice_settings(self):
        for widget in (self.design_choices_label, self.design_choices_entry):
            widget.grid() if self.design_kind.get() == "choice" else widget.grid_remove()

    def _render_designer(self):
        design = self.snapshot.get("phase") in {"empty", "design"}
        self.design_draft = copy.deepcopy(self.snapshot.get("draft"))
        self._draft_unsent = False
        self._choices_error = False
        self._reset_gesture()
        self.type_name.set((self.design_draft or {}).get("name", ""))
        self.mask_tree.delete(*self.mask_tree.get_children())
        fields = (self.design_draft or {}).get("fields", [])
        if self.design_selected not in {f["id"] for f in fields}:
            self.design_selected = fields[0]["id"] if fields else None
        for field in fields:
            self.mask_tree.insert("", "end", iid=field["id"], values=(field.get("label") or field.get("name") or "Unnamed field", (field.get("region") or {}).get("page", "Needs mask")))
        if self.design_selected:
            self.mask_tree.selection_set(self.design_selected)
        self._show_mask()
        if design:
            if not self._record():
                self.design_help.set("Browse Study fields or load PACE fields. Upload a PDF or image to draw masks for the fields you select.")
            elif self.design_draft is None:
                self.design_help.set("Choose Set up fields to create an extraction type for this source.")
            elif not (self.design_draft or {}).get("pages"):
                self.design_help.set("Text-only sources cannot define masks. Upload a PDF or image.")
            else:
                self.design_help.set("Draw answer areas; choose Study fields to assign exact names. Explicitly select a text identifier. Dates export as YYYY-MM-DD.")
                if any("region" not in field for field in fields):
                    self.design_help.set("Selected study fields need masks. Select a field, then choose Advanced > Form type > Redraw selected field. Choose a text identifier explicitly.")
                if not fields:
                    self.design_tool = "new"

    def _mask_selected(self, _event=None):
        if self._rendering or self.busy:
            return
        selection = self.mask_tree.selection()
        if not selection or selection[0] == self.design_selected:
            return
        target = selection[0]
        def select():
            self.design_selected = target
            self._show_mask()
            field = next((f for f in (self.design_draft or {}).get("fields", []) if f["id"] == target), {})
            if field.get("region"):
                self.page = field["region"]["page"]
            self._reset_gesture()
            self._render_page()
        self._persist_design(select)

    def _reset_gesture(self):
        self.design_start = None
        if self.design_drag_item is not None:
            self.canvas.delete(self.design_drag_item)
        self.design_drag_item = None

    def _set_mask_tool(self, tool):
        if self.busy or self.design_draft is None:
            return
        if tool == "redraw" and not self.design_selected:
            self.design_help.set("Select a field to redraw.")
            return
        self._reset_gesture()
        self.design_tool = tool
        self.canvas.configure(cursor="crosshair")
        self.design_help.set("Drag around the answer area on the source page.")

    def _mask_start(self, event):
        pace_redraw = self.design_tool == "pace-redraw" and self.pace_redraw_target is not None
        if self.busy or (self.design_draft is None and not pace_redraw) or not self.display_size:
            return
        point = (self.canvas.canvasx(event.x), self.canvas.canvasy(event.y))
        width, height = self.display_size
        if not (12 <= point[0] <= 12 + width and 12 <= point[1] <= 12 + height):
            return
        if not self.design_tool:
            for field in reversed(self.design_draft["fields"]):
                r = field.get("region", {})
                if r.get("page") == self.page and r["x"] <= (point[0] - 12) / width <= r["x"] + r["width"] and r["y"] <= (point[1] - 12) / height <= r["y"] + r["height"]:
                    self.mask_tree.selection_set(field["id"])
                    self._mask_selected()
                    return
            return
        self.design_start = point
        self.design_drag_item = self.canvas.create_rectangle(*point, *point, outline="#d16a18", width=3, dash=(5, 3))

    def _mask_motion(self, event):
        if self.design_start and self.design_drag_item is not None:
            self.canvas.coords(self.design_drag_item, *self.design_start, self.canvas.canvasx(event.x), self.canvas.canvasy(event.y))

    def _mask_end(self, event):
        if not self.design_start or not self.display_size or self.busy:
            return
        try:
            region = normalized_drag(self.design_start, (self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)), *self.display_size, self.page)
        except InputError as exc:
            (self.status if self.design_tool == "pace-redraw" else self.design_help).set(str(exc))
            self._reset_gesture()
            return
        self._reset_gesture()
        if self.design_tool == "pace-redraw":
            self._apply_pace_region(region)
            return
        self._add_mask(region, redraw=self.design_tool == "redraw")

    def redraw_pace_answer(self):
        if self.busy or self.snapshot.get("profile") != "pace-auto-v1" or not self._record() or not self.selected_field:
            return
        if self.selected_field == "record_id":
            self.status.set("This temporary row ID is for a new REDCap record and is separate from MRN. Check the patient group and source stickers.")
            return
        if self.selected_field in {"mrn", "patient_first", "patient_last", "patient_dob"}:
            self.status.set("Check the patient sticker. If its detected identity is wrong, correct the source PDF and reimport the patient's sources before review.")
            return
        def start():
            record = self._record()
            if record is None or not record.get("pages"):
                self.status.set("Select a patient PDF and source page before drawing its answer area.")
                return
            self._reset_gesture()
            self.pace_redraw_target = (record["id"], self.selected_field, record["revision"])
            self.design_tool = "pace-redraw"
            self.canvas.configure(cursor="crosshair")
            self.status.set("Draw around the answer text or selected option label. If it stays blank, choose the source answer from the fixed code list.")
        self._with_draft(start)

    def _apply_pace_region(self, region):
        target = self.pace_redraw_target
        self.pace_redraw_target = None
        self.design_tool = None
        self.canvas.configure(cursor="")
        if target is None or target[:2] != (self.selected_record, self.selected_field):
            self.status.set("Select the intended field and choose Redraw answer area again.")
            return
        record_id, field_name, revision = target
        self._submit("Reading corrected answer area", lambda: self.session.correct_pace_field(
            record_id, field_name, region, expected_revision=revision),
            lambda _: self.status.set("Answer area updated. Check the typed answer, confirm it, and save the form layout for reuse."))

    def save_pace_loadout(self):
        if self.busy:
            return
        path = filedialog.asksaveasfilename(parent=self.root, title="Save form layout. Rules only",
            defaultextension=".json", initialfile="pace-form-layout.json", filetypes=[("PACE form layout", "*.json")])
        if path:
            self._with_draft(lambda: self._submit("Saving PACE form layout", lambda: self.session.save_pace_loadout(path),
                lambda _: self.status.set("Form layout saved. It contains field rules and layout anchors, without patient answers.")))

    def load_pace_loadout(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(parent=self.root, title="Load form layout", filetypes=[("PACE form layout", "*.json")])
        if path:
            self._with_draft(lambda: self._submit("Applying matching PACE form layouts", lambda: self.session.load_pace_loadout(path),
                lambda _: self.status.set("Layouts loaded. Only matching forms use their answer areas. Review their new suggestions.")))

    def _add_mask(self, region, redraw=False):
        if self.busy or self.design_draft is None:
            return
        region = validate_region(region)
        if redraw:
            field = next((f for f in self.design_draft["fields"] if f["id"] == self.design_selected), None)
            if field:
                field["region"] = region
        else:
            key = uuid.uuid4().hex
            number = len(self.design_draft["fields"]) + 1
            used = {f["name"] for f in self.design_draft["fields"]}
            while f"field_{number}" in used:
                number += 1
            self.design_draft["fields"].append({"id": key, "name": f"field_{number}", "label": f"Field {number}", "type": "text", "required": False, "aliases": [], "region": region})
            self.design_selected = key
        self.design_tool = None
        self.canvas.configure(cursor="")
        self._draft_unsent = True
        self._persist_design()

    def add_mask_coordinates(self):
        if self.busy or self.design_draft is None or not self.design_draft["pages"]:
            self.status.set("Import a PDF or image and open Design masks first.")
            return
        self._persist_design(self._open_mask_coordinates)

    def _open_mask_coordinates(self):
        if self.busy or self.design_draft is None:
            return
        field = next((f for f in self.design_draft["fields"] if f["id"] == self.design_selected), {})
        region = field.get("region", {"page": self.page, "x": 0, "y": 0, "width": .2, "height": .05})
        dialog = tk.Toplevel(self.root)
        dialog.title("Add mask by coordinates")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Add an answer mask", style="Heading.TLabel").grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(frame, text="Percentages of the full page, measured from the top left.\nTab moves between fields; Enter adds the mask.", style="Small.TLabel").grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 12))
        variables = {}
        first = None
        for row, (key, label) in enumerate((("page", "Page"), ("x", "Left (%)"), ("y", "Top (%)"), ("width", "Width (%)"), ("height", "Height (%)")), 2):
            variables[key] = tk.StringVar(value=str(region[key]) if key == "page" else f'{region[key] * 100:.6g}')
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 16), pady=4)
            entry = ttk.Entry(frame, textvariable=variables[key], width=16)
            entry.grid(row=row, column=1, sticky="ew", pady=4)
            first = first or entry
        error = tk.StringVar()
        ttk.Label(frame, textvariable=error, style="Error.TLabel", wraplength=390).grid(row=7, column=0, columnspan=2, sticky="ew", pady=(8, 4))
        actions = ttk.Frame(frame)
        actions.grid(row=8, column=0, columnspan=2, sticky="e", pady=(6, 0))
        def add(_event=None):
            try:
                new_region = percentage_region(*(variables[key].get() for key in ("page", "x", "y", "width", "height")), len(self.design_draft["pages"]))
            except InputError as exc:
                error.set(str(exc))
                return "break"
            dialog.destroy()
            self.page = new_region["page"]
            self._add_mask(new_region, redraw=bool(field) and "region" not in field)
            return "break"
        ttk.Button(actions, text="Cancel", command=dialog.destroy).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Add mask", command=add).pack(side="left")
        dialog.bind("<Return>", add)
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.grab_set()
        dialog.wait_visibility()
        first.focus_force()
        first.selection_range(0, "end")

    def set_selected_value_type(self, kind):
        if not self.busy and self.design_draft is not None and self.design_selected:
            self.design_kind.set(kind)
            self._persist_design()

    def use_selected_identifier(self):
        if self.busy or self.design_draft is None or not self.design_selected:
            return
        if self.design_kind.get() != "text":
            self.design_help.set("Choose Text in Selected value type before using this field as the identifier.")
            return
        self.design_required.set(True)
        self.design_identifier.set(True)
        self._persist_design()

    def delete_mask(self):
        if self.busy or self.design_draft is None or not self.design_selected:
            return
        self.design_draft["fields"] = [f for f in self.design_draft["fields"] if f["id"] != self.design_selected]
        if self.design_draft["identifierField"] == self.design_selected:
            self.design_draft["identifierField"] = None
        self.design_selected = None
        self._draft_unsent = True
        self._persist_design()

    def start_design(self):
        if not self.busy:
            self._with_draft(lambda: self._submit("Opening extraction-type designer", lambda: self.session.start_design(self.selected_record)))

    def apply_form_type(self):
        if not self.busy:
            self._persist_design(lambda: self._submit("Applying masks and reprocessing documents", self.session.apply_draft))

    def discard_design(self):
        if not self.busy and self.snapshot.get("draft") is not None:
            if messagebox.askyesno("Discard type draft", "Discard the current mask and field edits? Your committed extraction type and source documents remain in this project.", parent=self.root):
                self._draft_unsent = False
                self._submit("Discarding extraction-type draft", self.session.discard_draft)

    def save_form_type(self):
        if self.busy:
            return
        path = filedialog.asksaveasfilename(parent=self.root, title="Save reusable extraction type (rules only)", defaultextension=".json", initialfile="extraction-type.json", filetypes=[("Extraction type", "*.json")])
        if path:
            self._persist_design(lambda: self._submit("Saving reusable extraction type", lambda: self.session.save_form_type(path), lambda _: self.status.set("Extraction type saved. It contains rules and masks only; load it for matching forms.")))

    def load_form_type(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(parent=self.root, title="Load reusable extraction type", filetypes=[("Extraction type", "*.json")])
        if path and self._confirm_schema_change():
            self._with_draft(lambda: self._submit("Loading extraction type and reprocessing documents", lambda: self.session.load_form_type(path)))

    def load_expected_fields(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(parent=self.catalog_window or self.root, title="Load expected fields from a blank spreadsheet", filetypes=[("Blank spreadsheets", "*.xlsx *.csv")])
        if path:
            self._with_draft(lambda: self._submit("Loading expected study fields", lambda: self.session.load_expected_fields(path), lambda _: self.show_study_fields()))

    def load_pace_fields(self):
        if not self.busy:
            self._with_draft(lambda: self._submit("Loading PACE expected fields", self.session.use_pace_template, lambda _: self.show_study_fields()))

    def show_study_fields(self):
        if self.catalog_window is not None and self.catalog_window.winfo_exists():
            self.catalog_window.lift()
            self.catalog_search.focus_set()
            self._refresh_catalog()
            return
        dialog = self.catalog_window = tk.Toplevel(self.root)
        dialog.title("Study fields")
        dialog.geometry("1060x700")
        dialog.minsize(800, 520)
        dialog.transient(self.root)
        def close():
            self.catalog_window = None
            dialog.destroy()
        dialog.protocol("WM_DELETE_WINDOW", close)
        dialog.bind("<Escape>", lambda _event: close())
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1)
        toolbar = ttk.Frame(frame)
        toolbar.grid(row=0, column=0, sticky="ew")
        ttk.Label(toolbar, text="Expected study fields", style="Heading.TLabel").pack(side="left")
        if self.snapshot.get("profile") != "pace-auto-v1":
            ttk.Button(toolbar, text="Load blank CSV / XLSX…", command=self.load_expected_fields).pack(side="right")
        catalog_help = ("Choose a PACE field present in the recognized source instrument, then draw its answer area. Variable names, types and choice codes are fixed."
                        if self.snapshot.get("profile") == "pace-auto-v1" else
                        "Choose the fields present on this source. Each selected field needs a mask; choose a text record identifier explicitly.")
        ttk.Label(frame, text=catalog_help, style="Small.TLabel", wraplength=990).grid(row=1, column=0, sticky="ew", pady=(8, 10))
        filters = ttk.Frame(frame)
        filters.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        filters.columnconfigure(1, weight=1)
        ttk.Label(filters, text="Search").grid(row=0, column=0, padx=(0, 6))
        self.catalog_search = ttk.Entry(filters, textvariable=self.catalog_query)
        self.catalog_search.grid(row=0, column=1, sticky="ew")
        self.catalog_search.bind("<KeyRelease>", lambda _event: self._refresh_catalog())
        self.catalog_instrument_combo = ttk.Combobox(filters, textvariable=self.catalog_instrument, state="readonly", width=30)
        self.catalog_instrument_combo.grid(row=0, column=2, padx=(10, 0))
        self.catalog_instrument_combo.bind("<<ComboboxSelected>>", lambda _event: self._refresh_catalog())
        body = ttk.Panedwindow(frame, orient="horizontal")
        body.grid(row=3, column=0, sticky="nsew")
        listing, self.catalog_tree = self._tree(body, ("name", "label", "state"), ("Exact variable", "Label", "Selected"), (195, 240, 90), 10)
        details = ttk.Frame(body, padding=(14, 0, 0, 0))
        body.add(listing, weight=3)
        body.add(details, weight=2)
        details.columnconfigure(0, weight=1)
        details.rowconfigure(0, weight=1)
        self.catalog_detail_text = tk.Text(details, wrap="word", width=38, height=12, relief="flat", background=BG, foreground=TEXT, padx=5, pady=5)
        detail_scroll = ttk.Scrollbar(details, orient="vertical", command=self.catalog_detail_text.yview)
        self.catalog_detail_text.configure(yscrollcommand=detail_scroll.set, state="disabled")
        self.catalog_detail_text.grid(row=0, column=0, sticky="nsew")
        detail_scroll.grid(row=0, column=1, sticky="ns")
        ttk.Button(details, text="Use field", command=self.use_catalog_field).grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 4))
        if self.snapshot.get("profile") != "pace-auto-v1":
            ttk.Button(details, text="Assign selected mask to this field", command=lambda: self.use_catalog_field(replace=True)).grid(row=2, column=0, columnspan=2, sticky="ew", pady=4)
        ttk.Label(frame, textvariable=self.catalog_count, style="Small.TLabel", wraplength=990).grid(row=4, column=0, sticky="ew", pady=(10, 0))
        self.catalog_tree.bind("<<TreeviewSelect>>", self._catalog_selected)
        self.catalog_tree.bind("<Return>", lambda _event: self.use_catalog_field())
        self._refresh_catalog()
        self.catalog_search.focus_set()

    def _refresh_catalog(self):
        if self.catalog_window is None or not self.catalog_window.winfo_exists():
            return
        entries = self.snapshot.get("expectedFields", [])
        instruments = self.snapshot.get("expectedInstruments", [])
        self.catalog_instrument_names = {item.get("label") or item["name"]: item["name"] for item in instruments}
        options = ["All instruments"] + list(self.catalog_instrument_names)
        if any(not field.get("instrument") for field in entries):
            options.append("Other / metadata")
        self.catalog_instrument_combo.configure(values=options)
        if self.catalog_instrument.get() not in options:
            self.catalog_instrument.set("All instruments")
        self.catalog_tree.delete(*self.catalog_tree.get_children())
        auto = self.snapshot.get("profile") == "pace-auto-v1"
        active = {field["name"]: field for field in (self._active_fields() if auto else (self.design_draft or {}).get("fields", self.snapshot["schema"]))}
        query = self.catalog_query.get().strip().casefold()
        selected_instrument = self.catalog_instrument.get()
        for field in entries:
            if query and query not in (field["name"] + " " + field.get("label", "")).casefold():
                continue
            if selected_instrument == "Other / metadata" and field.get("instrument"):
                continue
            if selected_instrument in self.catalog_instrument_names and field.get("instrument") != self.catalog_instrument_names[selected_instrument]:
                continue
            chosen = active.get(field["name"])
            state = ("On this patient" if chosen else "") if auto else "Masked" if chosen and chosen.get("region") else "Needs mask" if chosen else ""
            self.catalog_tree.insert("", "end", iid=field["name"], values=(field["name"], field.get("label", field["name"]), state))
        visible = self.catalog_tree.get_children()
        if self.catalog_selected in visible:
            self.catalog_tree.selection_set(self.catalog_selected)
        elif visible:
            self.catalog_tree.selection_set(visible[0])
        warnings = self.snapshot.get("expectedWarnings", [])
        self.catalog_count.set(f"{len(visible)} of {len(entries)} fields shown. " + (" ".join(warnings) if entries else "Load a blank template or choose Load PACE fields."))
        self._catalog_selected()

    def _catalog_selected(self, _event=None):
        selection = self.catalog_tree.selection()
        self.catalog_selected = selection[0] if selection else None
        field = next((item for item in self.snapshot.get("expectedFields", []) if item["name"] == self.catalog_selected), None)
        text = "Select a field to inspect its exact name and extraction rules."
        if field:
            lines = [field["name"], field.get("label", ""), "", "Value type: " + field.get("type", "text"),
                     "Instrument: " + (field.get("instrument") or "Unspecified"),
                     "Required in metadata: " + ("Yes" if field.get("required") else "No")]
            if field.get("sourcePage"):
                lines.append("Codebook page: " + str(field["sourcePage"]))
            if "min" in field or "max" in field:
                lines.append(f"Numeric bounds: {field.get('min', 'none')} to {field.get('max', 'none')}")
            if field.get("sourceDateFormat"):
                lines.append("Source date format: " + field["sourceDateFormat"] + "; exports use YYYY-MM-DD")
            if field.get("choices"):
                lines.extend(["", "Exact choice codes:"] + [f"{code} = {label}" for code, label in field["choices"].items()])
            if field.get("branching"):
                lines.extend(["", "Branching guidance:", field["branching"], "Review applicability manually. Branching is not executed."])
            if field.get("validation"):
                lines.extend(["", "Validation metadata: " + str(field["validation"])])
            if field.get("notes"):
                lines.extend(["", str(field["notes"])])
            lines.extend(["", "Review conditional requiredness, repeat rows, IDs, group assignments and completion values manually. Blank values stay blank."])
            text = "\n".join(lines)
        self.catalog_detail_text.configure(state="normal")
        self.catalog_detail_text.delete("1.0", "end")
        self.catalog_detail_text.insert("1.0", text)
        self.catalog_detail_text.configure(state="disabled")

    def use_catalog_field(self, replace=False):
        if self.busy or not self.catalog_selected:
            return
        name = self.catalog_selected
        if self.snapshot.get("profile") == "pace-auto-v1":
            record = self._record()
            if record is None:
                self.status.set("Add PDFs and check a patient group before adding a PACE field.")
                return
            record_id, page = record["id"], self.page
            def added(_result):
                self.selected_field = name
                if self.catalog_window is not None:
                    self.catalog_window.destroy()
                    self.catalog_window = None
                self.show_tab(0)
                self._render_fields()
                self.redraw_pace_answer()
            self._with_draft(lambda: self._submit("Adding source PACE field", lambda: self.session.add_pace_field(record_id, name, page), added))
            return
        field_id = self.design_selected if replace else None
        if replace and field_id is None:
            self.status.set("Select a field mask in Design masks before assigning it.")
            return
        def complete(_result):
            selected = next((field for field in (self.design_draft or {}).get("fields", []) if field["name"] == name), None)
            if selected:
                self.design_selected = selected["id"]
                self.mask_tree.selection_set(self.design_selected)
                self._show_mask()
                self._render_page()
            self.show_tab(0)
            if self.catalog_window is not None:
                self.catalog_window.destroy()
                self.catalog_window = None
            self.status.set("Field selected. Add its mask and explicitly choose a text record identifier before applying the type.")
        self._with_draft(lambda: self._submit("Selecting expected field", lambda: self.session.add_expected_field(name, field_id), complete))

    def _build_spreadsheet(self, parent):
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(3, weight=3)
        parent.rowconfigure(5, minsize=74)
        toolbar = ttk.Frame(parent)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self.import_template_button = ttk.Button(toolbar, text="Choose blank spreadsheet…", command=self.import_template)
        self.import_template_button.grid(row=0, column=0, sticky="w")
        self.use_fields_button = ttk.Button(toolbar, text="Use fields as columns", command=lambda: self._with_draft(lambda: self._submit("Preparing category columns", self.session.use_categories_as_columns)))
        self.use_fields_button.grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(parent, textvariable=self.mapping_label, style="Heading.TLabel", width=1).grid(row=1, column=0, sticky="ew", pady=5)
        configure = self.spreadsheet_options = ttk.Frame(parent)
        configure.grid(row=2, column=0, sticky="ew", pady=(0, 9))
        ttk.Label(configure, text="Worksheet", style="Small.TLabel").pack(side="left")
        self.sheet_combo = ttk.Combobox(configure, textvariable=self.sheet_var, state="readonly", width=20)
        self.sheet_combo.pack(side="left", padx=6)
        ttk.Label(configure, text="Header row", style="Small.TLabel").pack(side="left")
        ttk.Spinbox(configure, from_=1, to=2000, textvariable=self.header_var, width=5).pack(side="left", padx=6)
        ttk.Button(configure, text="Apply sheet / row", command=self.configure_template).pack(side="left")
        ttk.Label(configure, text="Changing these clears column assignments.", style="Small.TLabel").pack(side="left", padx=12)
        upper_viewport = self.mapping_workspace = ttk.Frame(parent)
        upper_viewport.grid(row=3, column=0, sticky="nsew")
        upper_viewport.rowconfigure(0, weight=1)
        upper_viewport.columnconfigure(0, weight=1)
        upper_canvas = tk.Canvas(upper_viewport, width=1, height=1, highlightthickness=0,
                                background=BG, yscrollincrement=16)
        upper_scroll = ttk.Scrollbar(upper_viewport, orient="vertical", command=upper_canvas.yview)
        upper_canvas.configure(yscrollcommand=upper_scroll.set)
        upper_canvas.grid(row=0, column=0, sticky="nsew")
        upper_scroll.grid(row=0, column=1, sticky="ns")
        upper = ttk.Panedwindow(upper_canvas, orient="horizontal")
        upper_window = upper_canvas.create_window(0, 0, anchor="nw", window=upper)
        def size_upper(_event=None):
            upper_canvas.itemconfigure(upper_window, width=upper_canvas.winfo_width(),
                                       height=max(upper.winfo_reqheight(), upper_canvas.winfo_height()))
            upper_canvas.configure(scrollregion=upper_canvas.bbox(upper_window))
        self._size_spreadsheet_upper = size_upper
        upper_canvas.bind("<Configure>", size_upper)
        upper_canvas.bind("<MouseWheel>", lambda event: upper_canvas.yview_scroll(-1 if event.delta > 0 else 1, "units"))
        sources = ttk.Frame(upper, padding=4)
        destinations = ttk.Frame(upper, padding=4)
        assignment = ttk.Frame(upper, padding=(12, 4))
        upper.add(sources, weight=2)
        upper.add(destinations, weight=4)
        upper.add(assignment, weight=3)
        def upper_changed(_event=None):
            self._constrain_panes(upper, 200, 260, 280)
            size_upper()
        upper.bind("<Configure>", upper_changed)
        for pane in (sources, destinations):
            pane.columnconfigure(0, weight=1)
            pane.rowconfigure(1, weight=1)
        ttk.Label(sources, text="Source categories", style="Heading.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 6))
        frame, self.source_tree = self._tree(sources, ("label", "name"), ("Label", "Variable"), (140, 110), 1)
        frame.grid(row=1, column=0, sticky="nsew")
        self.source_tree.bind("<ButtonPress-1>", self._drag_start)
        self.source_tree.bind("<ButtonRelease-1>", self._drag_drop)
        ttk.Label(sources, text="Drag a category to a destination, or select a destination and use its dropdown.", style="Small.TLabel", wraplength=240).grid(row=2, column=0, sticky="ew", pady=6)
        ttk.Label(destinations, text="Destination columns", style="Heading.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 6))
        destination_filters = ttk.Frame(destinations)
        destination_filters.grid(row=1, column=0, sticky="ew", pady=(0, 5))
        destination_filters.columnconfigure(0, weight=1)
        search = ttk.Entry(destination_filters, textvariable=self.destination_query)
        search.grid(row=0, column=0, sticky="ew")
        search.bind("<KeyRelease>", lambda _event: self._refresh_destinations())
        selection_filter = ttk.Combobox(destination_filters, textvariable=self.destination_filter, values=("All columns", "Unassigned", "Assigned", "Leave blank"), state="readonly", width=13)
        selection_filter.grid(row=0, column=1, padx=(5, 0))
        selection_filter.bind("<<ComboboxSelected>>", lambda _event: self._refresh_destinations())
        destinations.rowconfigure(1, weight=0)
        destinations.rowconfigure(2, weight=1)
        frame, self.destination_tree = self._tree(destinations, ("column", "source", "example"), ("Column", "Assigned category", "Example value"), (160, 150, 130), 1)
        frame.grid(row=2, column=0, sticky="nsew")
        self.destination_tree.bind("<<TreeviewSelect>>", self._destination_selected)
        assignment.columnconfigure(0, weight=1)
        ttk.Label(assignment, text="Assign selected column", style="Heading.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 6))
        ttk.Label(assignment, textvariable=self.mapping_column, wraplength=250).grid(row=1, column=0, sticky="w", pady=2)
        self.mapping_combo = ttk.Combobox(assignment, textvariable=self.mapping_choice, state="readonly")
        self.mapping_combo.grid(row=2, column=0, sticky="ew", pady=3)
        self.mapping_combo.bind("<<ComboboxSelected>>", self.assign_column)
        ttk.Label(assignment, textvariable=self.example_value, style="Small.TLabel", wraplength=250).grid(row=3, column=0, sticky="ew", pady=3)
        self.suggest_mapping_button = ttk.Button(assignment, text="Use suggested assignments", command=self.suggest_mapping)
        self.suggest_mapping_button.grid(row=4, column=0, sticky="ew", pady=(6, 3))
        self.blank_remaining_button = ttk.Button(assignment, text="Leave remaining columns blank…", command=self.leave_remaining_columns_blank)
        self.blank_remaining_button.grid(row=5, column=0, sticky="ew", pady=3)
        self.confirm_mapping_button = ttk.Button(assignment, text="Confirm column mapping", style="Accent.TButton", command=self.confirm_mapping)
        self.confirm_mapping_button.grid(row=6, column=0, sticky="ew", pady=3)
        self.mapping_state = ttk.Label(assignment, text="Mapping is unconfirmed", style="Small.TLabel", wraplength=250)
        self.mapping_state.grid(row=7, column=0, sticky="ew", pady=4)
        preview_toolbar = self.preview_toolbar = ttk.Frame(parent)
        preview_toolbar.grid(row=4, column=0, sticky="ew", pady=(8, 5))
        preview_toolbar.columnconfigure(1, weight=1)
        ttk.Label(preview_toolbar, text="Populated preview", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(preview_toolbar, textvariable=self.preview_range, style="Small.TLabel").grid(row=0, column=1, sticky="w", padx=12)
        self.previous_columns_button = ttk.Button(preview_toolbar, text="‹", width=2, style="Icon.TButton", command=lambda: self.move_preview_columns(-1))
        self.previous_columns_button.grid(row=0, column=2, padx=5)
        self.next_columns_button = ttk.Button(preview_toolbar, text="›", width=2, style="Icon.TButton", command=lambda: self.move_preview_columns(1))
        self.next_columns_button.grid(row=0, column=3)
        frame, self.preview_tree = self._tree(parent, ("state",), ("Status",), (120,), 1)
        self.spreadsheet_preview = frame
        frame.grid(row=5, column=0, sticky="nsew")
        self.preview_tree.bind("<<TreeviewSelect>>", lambda e: self._refresh_destinations())
        self._messages(parent, self.mapping_errors).grid(row=6, column=0, sticky="ew", pady=6)
        bottom = self.export_bar = ttk.Frame(parent)
        bottom.grid(row=7, column=0, sticky="ew", pady=(4, 0))
        bottom.columnconfigure(0, weight=1)
        ttk.Label(bottom, textvariable=self.export_help, style="Small.TLabel", wraplength=600).grid(row=0, column=0, sticky="w")
        self.export_csv_button = ttk.Button(bottom, text="Export CSV…", style="Accent.TButton", command=lambda: self.export("csv"))
        self.export_csv_button.grid(row=0, column=2, padx=5)
        self.export_xlsx_button = ttk.Button(bottom, text="Export XLSX…", style="Accent.TButton", command=lambda: self.export("xlsx"))
        self.export_xlsx_button.grid(row=0, column=1, padx=5)

    def _build_menu(self):
        for sequence in getattr(self, "_menu_bindings", []):
            self.root.unbind(sequence)
        self._menu_bindings = []
        auto = getattr(self, "snapshot", {}).get("profile") == "pace-auto-v1"
        self._menu_profile = getattr(self, "snapshot", {}).get("profile")
        previous_menu = getattr(self, "_menu", None)
        menu = tk.Menu(self.root)
        modifier = "Control" if os.name == "nt" else "Command"
        prefix = "Ctrl+" if os.name == "nt" else "⌘"
        def add(target, label, command, key=None, display=None):
            def guarded():
                if not self.busy and not self.closing:
                    command()
            options = {"label": label, "command": guarded}
            if key:
                options["accelerator"] = prefix + (display or key.upper())
                def shortcut(_event, action=guarded):
                    action()
                    return "break"
                sequence = f"<{modifier}-{key}>"
                self.root.bind(sequence, shortcut)
                self._menu_bindings.append(sequence)
            target.add_command(**options)
        file_menu = tk.Menu(menu, tearoff=False)
        for label, command, key in [
            ("New project", self.new_project, None),
            ("Open project…", self.open_project, None),
            ("Save project", self.save_project, None),
            ("Save project as…", lambda: self.save_project(save_as=True), "Shift-S"),
            ("Add documents…", self.import_forms, "i"),
        ] + ([("Capture from camera…", self.capture_from_camera, None)] if getattr(self, "camera_available", False) else []):
            add(file_menu, label, command, key, "⇧" + key[-1] if key and key.startswith("Shift-") else None)
        file_menu.add_separator()
        file_menu.add_command(label="Set up REDCap project…", command=lambda: self.show_redcap_setup())
        file_menu.add_separator()
        file_menu.add_command(label="Close", command=self.request_close)
        menu.add_cascade(label="File", menu=file_menu)
        advanced_menu = tk.Menu(menu, tearoff=False)
        advanced_menu.add_checkbutton(label="Show advanced controls", variable=self.advanced_var, command=self._refresh_presentation)
        advanced_menu.add_separator()
        documents_menu = tk.Menu(advanced_menu, tearoff=False)
        if not auto:
            add(documents_menu, "Combine PDFs for one patient…", self.combine_patient_pdfs)
        else:
            add(documents_menu, "Check patient groups…", self.show_pace_groups)
        add(documents_menu, "Remove selected document", self.remove_document)
        advanced_menu.add_cascade(label="Documents", menu=documents_menu)
        type_menu = tk.Menu(advanced_menu, tearoff=False)
        if not auto:
            for label, action in (("Design masks", self.start_design), ("Draw new field", lambda: self._set_mask_tool("new")),
                              ("Add mask by coordinates…", self.add_mask_coordinates),
                              ("Redraw selected field", lambda: self._set_mask_tool("redraw")), ("Delete selected field", self.delete_mask),
                              ("Apply extraction type", self.apply_form_type), ("Save extraction type…", self.save_form_type),
                              ("Load extraction type…", self.load_form_type),
                              ("Edit type name", lambda: self._focus_editor(self.type_name_entry)),
                              ("Edit field name", lambda: self._focus_editor(self.design_name_entry))):
                key = "Shift-L" if label == "Load extraction type…" else None
                add(type_menu, label, action, key, "⇧L" if key else None)
            add(type_menu, "Use selected field as record identifier", self.use_selected_identifier)
            value_type_menu = tk.Menu(type_menu, tearoff=False)
            for kind in ("text", "integer", "number", "date", "choice"):
                add(value_type_menu, kind.title(), lambda selected=kind: self.set_selected_value_type(selected))
            type_menu.add_cascade(label="Selected value type", menu=value_type_menu)
            type_menu.add_separator()
        add(type_menu, "Study fields…", self.show_study_fields)
        if not auto:
            add(type_menu, "Load PACE fields", self.load_pace_fields)
        add(type_menu, "PACE automatic review", self.use_pace_auto_profile, "Shift-U", "⇧U")
        add(type_menu, "Save form layout…", self.save_pace_loadout)
        add(type_menu, "Load form layout…", self.load_pace_loadout)
        if not auto:
            add(type_menu, "Load expected fields from blank CSV / XLSX…", self.load_expected_fields)
        add(type_menu, "Use selected study field", self.use_catalog_field)
        if auto:
            add(type_menu, "Redraw answer area", self.redraw_pace_answer)
        else:
            add(type_menu, "Assign selected mask to study field", lambda: self.use_catalog_field(replace=True))
        advanced_menu.add_cascade(label="PACE fields and layouts" if auto else "Form type", menu=type_menu)
        review_menu = tk.Menu(advanced_menu, tearoff=False)
        add(review_menu, "Show review forms", lambda: self.show_tab(0), "1")
        review_menu.add_separator()
        add(review_menu, "Previous document", lambda: self.move_document(-1), "Shift-P", "⇧P")
        add(review_menu, "Next document", lambda: self.move_document(1), "Shift-N", "⇧N")
        add(review_menu, "Previous field", lambda: self.move_field(-1), "bracketleft", "[")
        add(review_menu, "Next field", lambda: self.move_field(1), "bracketright", "]")
        add(review_menu, "Confirm current field against source and next", self.confirm_and_next, "k")
        add(review_menu, "Save review draft", self.save_review)
        add(review_menu, "Edit current answer", self.focus_answer, "l", "L")
        add(review_menu, "Expand text answer…", self.expand_answer)
        add(review_menu, "Edit reviewer name", lambda: self.focus_answer(reviewer=True), "Shift-R", "⇧R")
        add(review_menu, "Approve patient", self.approve_record, "Shift-A", "⇧A")
        if auto:
            add(review_menu, "Check patient group…", self.check_pace_identity)
            add(review_menu, "Redraw answer area", self.redraw_pace_answer)
        add(review_menu, "Correction report…", self.show_correction_report)
        review_menu.add_separator()
        add(review_menu, "Previous source page", lambda: self.change_page(-1))
        add(review_menu, "Next source page", lambda: self.change_page(1))
        add(review_menu, "Show patient bundle sources…", self.show_bundle_sources)
        add(review_menu, "Scroll source up", lambda: self.scroll_source(-1))
        add(review_menu, "Scroll source down", lambda: self.scroll_source(1))
        add(review_menu, "Fit source width", self.fit_page)
        advanced_menu.add_cascade(label="Review", menu=review_menu)
        source_menu = tk.Menu(advanced_menu, tearoff=False)
        add(source_menu, "Zoom in", lambda: self.change_zoom(1.25))
        add(source_menu, "Zoom out", lambda: self.change_zoom(.8))
        add(source_menu, "Fit source width", self.fit_page)
        advanced_menu.add_cascade(label="Source view", menu=source_menu)
        spreadsheet_menu = tk.Menu(advanced_menu, tearoff=False)
        add(spreadsheet_menu, "Show categories and spreadsheet", lambda: self.show_tab(1), "Shift-B", "⇧B")
        add(spreadsheet_menu, "Import XLSX / CSV…", self.import_template)
        if not auto:
            add(spreadsheet_menu, "Use categories as columns", lambda: self._with_draft(lambda: self._submit("Preparing category columns", self.session.use_categories_as_columns)), "Shift-C", "⇧C")
        spreadsheet_menu.add_separator()
        add(spreadsheet_menu, "Use suggested assignments", self.suggest_mapping)
        add(spreadsheet_menu, "Leave remaining columns blank…", self.leave_remaining_columns_blank)
        add(spreadsheet_menu, "Confirm column mapping", self.confirm_mapping, "Shift-M", "⇧M")
        add(spreadsheet_menu, "Previous preview columns", lambda: self.move_preview_columns(-1))
        add(spreadsheet_menu, "Next preview columns", lambda: self.move_preview_columns(1))
        spreadsheet_menu.add_separator()
        self.export_menu_entries = []
        add(spreadsheet_menu, "Export CSV…", lambda: self.export("csv"))
        self.export_menu_entries.append((spreadsheet_menu, spreadsheet_menu.index("end"), "csv"))
        add(spreadsheet_menu, "Export XLSX…", lambda: self.export("xlsx"), "Shift-E", "⇧E")
        self.export_menu_entries.append((spreadsheet_menu, spreadsheet_menu.index("end"), "xlsx"))
        advanced_menu.add_cascade(label="Spreadsheet", menu=spreadsheet_menu)
        menu.add_cascade(label="Advanced", menu=advanced_menu)
        help_menu = tk.Menu(menu, tearoff=False)
        help_menu.add_command(label="Guided walkthrough", command=self.start_tour)
        help_menu.add_separator()
        sample_menu = tk.Menu(help_menu, tearoff=False)
        add(sample_menu, "Friendly example", lambda: self.load_template_sample("friendly"))
        add(sample_menu, "Raw example", lambda: self.load_template_sample("raw"))
        help_menu.add_cascade(label="Fictional practice templates", menu=sample_menu)
        help_menu.add_command(label=f"About {PRODUCT_NAME}", command=lambda: messagebox.showinfo(PRODUCT_NAME, "Local PACE form review and spreadsheet export.\n\nAdd one or several PDFs. Check the proposed patient groups against MRN, name and birth date on every source sticker. Review and confirm each typed answer before approving the patient.\n\nRedraw an answer area to correct its source. Save form layouts to reuse field rules on matching recognized forms. Layouts contain rules and anchors without patient answers. Choice answers must use the supplied PACE codes; an ambiguous mark needs manual review.\n\nExports contain one row per approved patient using the 512 PACE columns. Temporary row IDs are separate from MRN and are for new REDCap records. Select automatic record numbering during REDCap import.\n\nUse small batches within the existing file and memory limits. Projects retain original PDFs and review answers. Reopening requires fresh patient and field confirmation.\n\n" + COPYRIGHT_NOTICE, parent=self.root))
        menu.add_cascade(label="Help", menu=help_menu)
        self.root.configure(menu=menu)
        self._menu = menu
        if previous_menu is not None:
            previous_menu.destroy()

    def _domain_loop(self):
        while True:
            command = self.commands.get()
            if command is None:
                return
            operation_id, function = command
            try:
                result = function()
                state = self.session.snapshot() if not self.session.closed else None
                event = ("done", operation_id, result, state)
            except Exception as exc:
                # Do not log source paths, payloads, tracebacks or document contents.
                text = str(exc)[:500] if isinstance(exc, (InputError, ValueError)) else "The operation could not be completed. Check the file and try again."
                event = ("error", operation_id, text, self.session.snapshot() if not self.session.closed else None)
            finally:
                self.session.end_operation()
            self.events.put(event)

    def _submit(self, title, function, callback=None):
        if self.busy or self.closing:
            return False
        self.session.begin_operation()
        self.busy = True
        self._operation_id += 1
        self._callback = callback
        self.status.set(title + "…")
        self._set_busy(True)
        self.commands.put((self._operation_id, function))
        return True

    def _poll(self):
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "progress":
                    if event[1] == self._operation_id:
                        self.status.set(f"Processing document {event[2]} of {event[3]}…")
                    continue
                kind, operation_id, result, state = event
                if operation_id != self._operation_id:
                    continue
                callback, self._callback = self._callback, None
                self.busy = False
                self._set_busy(False)
                if state is not None:
                    self._render(state)
                if self.closing:
                    if kind == "error":
                        messagebox.showwarning("Workspace cleanup", "The workspace could not be fully cleaned up. Local temporary files may remain. Close the app and remove them when no processing is running.", parent=self.root)
                    self._finish_close()
                    return
                if kind != "error":
                    self._capture_draft_tried = False
                if self._after_busy:
                    action, self._after_busy = self._after_busy, None
                    action()
                    continue
                if kind == "error":
                    self.status.set(result)
                    messagebox.showerror(PRODUCT_NAME, result, parent=self.root)
                else:
                    self.status.set("Ready.")
                    if callback:
                        callback(result)
        except queue.Empty:
            pass
        if not self.busy and not self.closing:
            self._start_next_queued_capture()
        self.root.after(60, self._poll)

    def _set_busy(self, busy):
        if busy:
            self._disabled_states = []
            capture_toplevel = getattr(getattr(self, "capture_window", None), "window", None)
            keep_enabled = (getattr(self, "cancel_button", None), getattr(self, "camera_button", None))
            def disable(widget):
                for child in widget.winfo_children():
                    if child is capture_toplevel:
                        continue
                    if isinstance(child, (ttk.Button, ttk.Menubutton, ttk.Entry, ttk.Combobox, ttk.Checkbutton, ttk.Spinbox)) and child not in keep_enabled:
                        self._disabled_states.append((child, child.state()))
                        child.state(["disabled"])
                    disable(child)
            disable(self.root)
            self.progress.grid()
            self.progress.start(15)
            self.cancel_button.state(["!disabled"])
            self._set_export_controls(False)
        else:
            for widget, old in self._disabled_states:
                if widget.winfo_exists():
                    widget.state(["!disabled"])
                    widget.state(old)
            self._disabled_states = []
            self.progress.stop()
            self.progress.grid_remove()
            self.cancel_button.state(["disabled"])
        self._refresh_presentation()

    def _refresh_presentation(self, _event=None):
        state = self.snapshot
        phase = state.get("phase", "empty")
        review = phase == "review"
        auto = state.get("profile") == "pace-auto-v1"
        draft = state.get("draft") is not None
        advanced = self.advanced_var.get()
        record = self._record()
        template = state.get("template")
        mapping = review and template is not None
        field = next((field for field in state["schema"] if field["name"] == self.selected_field), {})
        spreadsheet = self.notebook.index("current") == 1
        required_blank = bool(record and field.get("required") and not self.review_values.get(field.get("name"))
                              and field.get("name") in record.get("sourceContext", {}).get("unansweredFields", []))
        self.confirm_check.configure(text="Confirmed blank in source (required)" if required_blank else "Confirmed against source")
        self.confirm_next_button.configure(text="Confirm blank & next" if required_blank else "Confirm & next")

        def show(widget, visible):
            if visible:
                widget.grid()
            else:
                focus = self.root.focus_get()
                if focus is not None and (focus is widget or str(focus).startswith(str(widget) + ".")):
                    self.notebook.focus_set()
                widget.grid_remove()

        show(self.setup_fields_button, not draft and not review)
        show(self.layouts_button, auto and advanced)
        show(self.check_groups_button, auto and bool(state.get("pendingPatientGroups")))
        show(self.camera_button, self.camera_available)
        show(self.answer_tools_button, auto and record is not None and advanced)
        # The group check is a required step; once done, rechecking lives in the Review menu.
        show(self.check_patient_button, auto and record is not None and (advanced or not record.get("paceIdentityConfirmed")))
        if advanced and not self.confirm_check.winfo_manager():
            self.confirm_check.pack(anchor="w", pady=2, before=self.review_actions)
        elif not advanced and self.confirm_check.winfo_manager():
            self.confirm_check.pack_forget()
        self.check_patient_button.configure(text="Group checked · recheck…" if record and record.get("paceIdentityConfirmed") else "Check patient group")
        self.approve_button.configure(text="Approve patient" if auto else "Approve document")
        self.queue_heading.configure(text="Patient queue" if auto else "Document queue")
        show(self.design_panel, not review and draft)
        if review and record is None:
            hint = ("Add one or several PDFs. Check MRN, name and birth date on each source before confirming the proposed patient groups. Use small batches within the 20 MiB session limit."
                    if auto else
                    "Choose Add documents for NEU clinic PDFs. Review each source before export."
                    if state.get("profile") == "neurology-training-v1" else
                    "Add documents and choose Combine PDFs for one patient. Confirm the study record ID and source group before reviewing answers.")
        else:
            hint = "Set up fields to name the answers you need. Draw their answer areas, then apply the type to begin review."
        self.empty_design_hint.configure(text=hint)
        show(self.empty_design_hint, not review and not draft or review and record is None)
        for widget in (self.review_heading, self.review_field_frame, self.review_editor, self.review_triage):
            show(widget, review and record is not None)
        show(self.remove_document_button, advanced and record is not None)
        show(self.source_tools, bool(record and record.get("pages")))
        show(self.bundle_sources_button, advanced and bool(record and record.get("bundleSources")))
        for widget in self.advanced_mask_buttons + [self.coordinates_button]:
            show(widget, advanced)
        self.draw_field_button.grid_configure(columnspan=1 if advanced else 3)
        show(self.save_review_button, advanced)
        show(self.expand_answer_button, advanced and review and field.get("type") == "text")
        show(self.spreadsheet_options, mapping and advanced)
        for widget in (self.mapping_workspace, self.preview_toolbar, self.spreadsheet_preview, self.export_bar):
            show(widget, mapping)
        self.import_template_button.configure(text="Import study fields from blank spreadsheet…" if not review else "Replace blank spreadsheet…" if template else "Choose blank spreadsheet…")
        show(self.import_template_button, not mapping or advanced)
        show(self.use_fields_button, review and (template is None or advanced))
        show(self.suggest_mapping_button, mapping and advanced)
        remaining = sum(column["name"] not in self.mappings for column in template["columns"]) if template else 0
        show(self.blank_remaining_button, mapping and remaining > 0)
        show(self.confirm_mapping_button, mapping)
        for widget in (self.previous_columns_button, self.next_columns_button):
            show(widget, mapping and len(template["columns"]) > 12)
        show(self.export_xlsx_button, mapping and (template.get("format") == "xlsx" or self._xlsx_convertible(template)))
        show(self.export_csv_button, mapping and template.get("format") == "csv")
        show(self.cancel_button, self.busy)
        if not review:
            self.mapping_label.set("Set up fields first; column mapping follows Apply type.")
            self.mapping_errors.set("Import a blank spreadsheet for expected field names. On Design & review, draw their answer areas and apply the type.")
        if spreadsheet and not review:
            self.task_hint.set("Import study fields, draw their answer areas, then apply the type before mapping and export.")
        elif draft:
            self.task_hint.set("Name the fields and draw their answer areas. Choose a record identifier, then apply the type.")
        elif auto and record is None:
            self.task_hint.set("Add PDFs and check patient groups. Use small batches. Each patient supports 16 PDFs and 32 pages including its cover.")
        elif auto:
            self.task_hint.set("Check the patient group, confirm each answer, then approve the patient and export. Redraw an answer area to correct its source.")
        elif review and record is None and state.get("profile") == "neurology-training-v1":
            self.task_hint.set("Add clinic forms as separate documents, then review their answers.")
        elif review and record is None:
            self.task_hint.set("Add PDFs for one patient, confirm their record ID, then review the extracted answers.")
        elif review:
            self.task_hint.set("Confirm each answer against its source, approve the document, then map and export.")
        else:
            self.task_hint.set("Add documents, set up fields, then review answers before mapping and export.")

    def _render(self, state):
        self._rendering = True
        self.snapshot = state
        if hasattr(self, "_menu_profile") and self._menu_profile != state.get("profile"):
            self._build_menu()
        ids = {r["id"] for r in state["records"]}
        if self.selected_record not in ids:
            self.selected_record = state["records"][0]["id"] if state["records"] else None
            self.selected_field = None
            self.page = 1
        self.queue_tree.delete(*self.queue_tree.get_children())
        staging = state.get("profile") == "neurology-training-v1"
        if staging:
            self.mode_label.set("NEU clinic forms · review required\nDocument staging · study REDCap mapping pending")
            columns = ("document", "state")
            headings = ("Assessment", "Review")
            widths = (155, 75)
        else:
            definition = state.get("formType")
            profile_name = {"pace-auto-v1": "PACE automatic review · one row per patient",
                            "pace-printed-v1": "PACE printed forms · review required",
                            "sih-clinic-v1": "SIH clinic forms · review required"}.get(state.get("profile"))
            type_name = definition["name"] if definition else profile_name or "Create your own extraction type"
            self.mode_label.set("LOCAL DESKTOP · " + state.get("phase", "review").upper() + "\n" + type_name)
            columns, headings, widths = ("document", "state"), ("Patient" if state.get("profile") == "pace-auto-v1" else "Document", "Review"), (96, 58)
        self.queue_tree.configure(columns=columns)
        self.queue_tree.configure(style="StagingQueue.Treeview" if staging else "Treeview")
        for name, heading, width in zip(columns, headings, widths):
            self.queue_tree.heading(name, text=heading)
            self.queue_tree.column(name, width=width, minwidth=75 if staging and name == "state" else 65, stretch=not (staging and name == "state"))
        approved = 0
        for record in state["records"]:
            approved += record["status"] == "approved"
            applicable = set(record.get("applicableFields", [field["name"] for field in state["schema"]]))
            checked = len(set(record["confirmed"]) & applicable)
            review = "Approved" if record["status"] == "approved" else f"{checked}/{len(applicable)}" + ("" if staging or record.get("bundleSources") else " checked")
            if not state["schema"]:
                review = "Setup"
            if record.get("groupConflict") or record.get("profileBlockingIssues"):
                review = "Conflict" if staging else review + " • conflict"
            values = record["values"]
            filename = record["filename"]
            if staging:
                concise = filename if len(filename) <= 22 else filename[:12] + "…" + filename[-9:]
                details = " · ".join(value for value in (values.get("instrument_family", ""), values.get("form_date", "")) if value)
                row = (concise + ("\n" + details if details else ""), review)
            else:
                if state.get("profile") == "pace-auto-v1":
                    row = (f'MRN {values.get("mrn", "")}' + "\n" + " ".join(value for value in (values.get("patient_first", ""), values.get("patient_last", "")) if value), review)
                else:
                    row = (f'Patient {record["bundleRecordId"]}' if record.get("bundleSources") else filename, review)
            self.queue_tree.insert("", "end", iid=record["id"], values=row)
        if staging:
            groups = state.get("patientGroups", [])
            conflicts = sum(bool(group.get("conflict")) for group in groups)
            self.queue_label.set(f'{len(ids)} documents · {len(groups)} MRN groups\n{approved} approved · {conflicts} group conflicts')
        else:
            noun = "patient" if state.get("profile") == "pace-auto-v1" else "document"
            self.queue_label.set(f'{len(ids)} {noun}{"" if len(ids) == 1 else "s"} · {approved} approved')
        if self.selected_record:
            self.queue_tree.selection_set(self.selected_record)
        # Keep the name the reviewer typed while they move between patients in a batch.
        self.reviewer_var.set(state.get("reviewer") or self.reviewer_var.get())
        path = state.get("projectPath")
        self.project_label.configure(text=(Path(path).name if path else "Unsaved project") + ("  •" if state["dirty"] else ""))
        self.editor_dirty = False
        record = self._record()
        self.review_values = dict(record["values"]) if record else {}
        self.review_confirmed = set(record["confirmed"]) if record else set()
        self.mappings = dict(state["template"]["mappings"]) if state.get("template") else {}
        self.mapping_dirty = False
        self._render_designer()
        self._render_fields()
        self._render_page()
        self._render_spreadsheet()
        self._refresh_catalog()
        self._rendering = False
        self._refresh_presentation()

    def _record(self):
        return next((r for r in self.snapshot["records"] if r["id"] == self.selected_record), None)

    def _active_fields(self):
        record = self._record()
        applicable = record.get("applicableFields") if record else None
        names = set(applicable) if applicable is not None else None
        fields = [field for field in self.snapshot["schema"] if names is None or field["name"] in names]
        if self.snapshot.get("profile"):
            fields.sort(key=lambda field: field["name"] == "document_id")
        return fields

    def _queue_selected(self, _event=None):
        if self._rendering or self.busy:
            return
        selection = self.queue_tree.selection()
        if not selection or selection[0] == self.selected_record:
            return
        target = selection[0]
        self._with_draft(lambda: self._select_record(target))

    def _select_record(self, record_id):
        self.pace_redraw_target = None
        if self.design_tool == "pace-redraw":
            self.design_tool = None
            self.canvas.configure(cursor="")
        self.selected_record = record_id
        self.selected_field = None
        self.page = 1
        self._render(self.snapshot)

    def move_document(self, delta):
        if self.busy or self.closing:
            return
        ids = [record["id"] for record in self.snapshot["records"]]
        if not ids:
            return
        index = ids.index(self.selected_record) if self.selected_record in ids else 0
        target = ids[max(0, min(len(ids) - 1, index + delta))]
        if target != self.selected_record:
            self._with_draft(lambda: self._select_record(target))

    @staticmethod
    def _display_value(field, value):
        if field.get("type") == "choice" and value in field.get("choices", {}):
            return f'{field["choices"][value]} ({value})'
        return value

    def _attention_reason(self, record, field, errors):
        """Why a reviewer should look at this answer, or "" when the reader matched it cleanly."""
        name = field["name"]
        return review_log.attention_reason(self.snapshot["schema"], record, name, self.review_values.get(name, ""),
                                           errors, saved=record["values"].get(name))

    def _triage(self):
        """Return [(field, reason)] for the selected record plus validation errors."""
        record = self._record()
        if not record:
            return [], {}
        errors = validate_values(self.snapshot["schema"], self.review_values, record)
        return [(field, self._attention_reason(record, field, errors)) for field in self._active_fields()], errors

    def _render_fields(self):
        self.field_tree.delete(*self.field_tree.get_children())
        triage, errors = self._triage()
        mode = self.answer_filter.get()
        shown = []
        for field, reason in triage:
            name = field["name"]
            confirmed = name in self.review_confirmed
            if mode == ANSWER_FILTERS[1] and not reason or mode == ANSWER_FILTERS[2] and confirmed:
                continue
            tag = "invalid" if name in errors else "confirmed" if confirmed else "attention" if reason else ""
            check = "⚠" if name in errors else "✓" if confirmed else ""
            self.field_tree.insert("", "end", iid=name, tags=(tag,) if tag else (),
                                   values=(field["label"], self._display_value(field, self.review_values.get(name, "")), reason, check))
            shown.append(field)
        confirmed = sum(field["name"] in self.review_confirmed for field, _ in triage)
        flagged = sum(bool(reason) and field["name"] not in self.review_confirmed for field, reason in triage)
        matched = sum(not reason and field["name"] not in self.review_confirmed for field, reason in triage)
        self.answer_summary.set(f"{confirmed}/{len(triage)} confirmed · " + (f"{flagged} highlighted to check" if flagged else "nothing highlighted left"))
        self.confirm_matched_button.configure(text=f"Confirm {matched} matched" if matched else "All matched confirmed")
        self.confirm_matched_button.state(["!disabled"] if matched and not self.busy else ["disabled"])
        fields = shown
        names = {field["name"] for field in fields}
        if self.selected_field not in names:
            self.selected_field = "patient_mrn" if self.snapshot.get("profile") and "patient_mrn" in names else fields[0]["name"] if fields else None
        if self.selected_field is None:
            self.field_title.set("Nothing left in this view" if triage else "No applicable fields")
            self.value_var.set("")
            return
        self.field_tree.selection_set(self.selected_field)
        self.field_tree.see(self.selected_field)
        self._show_field()

    def _field_selected(self, _event=None):
        if self._rendering or self.busy:
            return
        selection = self.field_tree.selection()
        if selection and selection[0] in {field["name"] for field in self._active_fields()} and selection[0] != self.selected_field:
            if self.design_tool == "pace-redraw" and selection[0] != self.selected_field:
                self.pace_redraw_target = None
                self.design_tool = None
                self.canvas.configure(cursor="")
            self.selected_field = selection[0]
            self._show_field()
            record = self._record()
            evidence = record.get("evidence", {}).get(self.selected_field) if record else None
            field = next(f for f in self.snapshot["schema"] if f["name"] == self.selected_field)
            page = (evidence or {}).get("page", (field.get("region") or {}).get("page"))
            if page:
                self.page = page
            self._render_page()

    def move_field(self, delta):
        if self.busy or self.closing:
            return
        names = list(self.field_tree.get_children())
        if not names:
            return
        index = names.index(self.selected_field) if self.selected_field in names else 0
        target = names[max(0, min(len(names) - 1, index + delta))]
        self._select_field(target)

    def _select_field(self, target):
        if target not in self.field_tree.get_children():
            return
        self.field_tree.selection_set(target)
        self.field_tree.focus(target)
        self.field_tree.see(target)
        self._field_selected()

    def _next_unconfirmed(self, after):
        names = list(self.field_tree.get_children())
        start = names.index(after) + 1 if after in names else 0
        return next((name for name in names[start:] + names[:start] if name != after and name not in self.review_confirmed), None)

    def confirm_and_next(self):
        if self.busy or self.closing or not self._record() or not self.selected_field:
            return
        target = self._next_unconfirmed(self.selected_field)
        command = self._review_command(confirm=(self.selected_field, True))
        def advance(_result):
            if target:
                self._select_field(target)
            else:
                self.status.set("Every answer in this view is confirmed. Enter your name and approve the patient.")
        self._submit("Saving current field confirmation", command, advance)

    def confirm_matched(self):
        """Confirm every unedited answer the reader matched to a source box, in one save.

        Highlighted answers (blank, unreadable, inferred, invalid, edited) are left for
        individual review, so the reviewer only scans the clean rows and fixes exceptions.
        """
        record = self._record()
        if self.busy or self.closing or not record:
            return
        triage, _ = self._triage()
        names = [field["name"] for field, reason in triage if not reason and field["name"] not in self.review_confirmed]
        if not names:
            self.status.set("No unconfirmed matched answers remain. Check the highlighted rows.")
            return
        remaining = sum(bool(reason) and field["name"] not in self.review_confirmed for field, reason in triage)
        self.review_confirmed |= set(names)
        def done(_result):
            self.answer_filter.set(ANSWER_FILTERS[2] if remaining else ANSWER_FILTERS[0])
            self._render_fields()
            self.status.set(f"Confirmed {len(names)} matched answers. " + (f"{remaining} highlighted answers still need a look." if remaining else "Enter your name and approve the patient."))
        self._submit(f"Confirming {len(names)} matched answers", self._review_command(), done)

    def show_tab(self, index):
        self.notebook.select(index)
        # Keep a hidden answer editor from retaining focus after navigation.
        self.notebook.focus_set()

    def focus_answer(self, reviewer=False):
        if self.busy or self.closing:
            return
        field = next((field for field in self.snapshot["schema"] if field["name"] == self.selected_field), {})
        widget = self.reviewer_entry if reviewer else self.choice if field.get("type") == "choice" else self.entry
        self._focus_editor(widget)

    def _focus_editor(self, widget):
        if self.busy or self.closing:
            return
        self.show_tab(0)
        def focus():
            if not self.busy and not self.closing and widget.winfo_exists() and widget.winfo_ismapped():
                self.root.lift()
                widget.focus_force()
                widget.selection_range(0, "end")
        # Native menu dismissal restores the old focus after its command returns.
        self.root.after_idle(focus)

    def expand_answer(self):
        if self.busy or self.closing or not self._record():
            return
        field = next((field for field in self._active_fields() if field["name"] == self.selected_field), None)
        if not field or field["type"] != "text":
            self.status.set("Expanded editing is available for text answers. Use the current field control for other types.")
            return
        selected = (self.selected_record, self.selected_field)
        dialog = tk.Toplevel(self.root)
        dialog.title("Edit answer • " + field["label"])
        dialog.geometry("720x460")
        dialog.minsize(440, 280)
        dialog.transient(self.root)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        ttk.Label(frame, text=field["label"], style="Heading.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 8))
        editor = tk.Text(frame, wrap="word", undo=True, width=1, height=1, padx=10, pady=10)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=editor.yview)
        editor.configure(yscrollcommand=scroll.set)
        editor.grid(row=1, column=0, sticky="nsew")
        scroll.grid(row=1, column=1, sticky="ns")
        editor.insert("1.0", self.value_var.get())
        ttk.Label(frame, text="Applying an edit clears this field's confirmation. Check the complete answer against its source.", style="Small.TLabel", wraplength=640).grid(row=2, column=0, sticky="w", pady=8)
        buttons = ttk.Frame(frame)
        buttons.grid(row=3, column=0, sticky="e")
        def apply(_event=None):
            if self.busy or self.closing:
                return "break"
            if selected != (self.selected_record, self.selected_field):
                messagebox.showwarning("Selection changed", "Reopen the expanded editor for the currently selected field.", parent=dialog)
                return "break"
            self.value_var.set(editor.get("1.0", "end-1c"))
            dialog.destroy()
            return "break"
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="left", padx=6)
        ttk.Button(buttons, text="Apply answer", command=apply).pack(side="left")
        dialog.bind("<Control-Return>" if os.name == "nt" else "<Command-Return>", apply)
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.lift()
        dialog.focus_force()
        editor.focus_set()

    def _unsupported_pace_layout_message(self, record):
        if self.snapshot.get("profile") != "pace-printed-v1" or not record:
            return None
        context = record.get("sourceContext")
        if (not isinstance(context, dict) or context.get("profile") != "pace-printed-v1"
                or any(not isinstance(context.get(key), list) for key in
                       ("recordIds", "identities", "instruments", "instrumentStarts", "unansweredFields", "blockingIssues"))
                or context["instruments"] or context["instrumentStarts"]):
            return None
        return ("Unsupported PACE layout in this older reader project. Save this project, start a new PACE automatic project, "
                "and add the original PDFs to recognize supported clinic and HIT-6 forms. Unknown layouts remain blocked.")

    def _show_field(self):
        field = next((f for f in self.snapshot["schema"] if f["name"] == self.selected_field), None)
        if not field:
            return
        self._rendering = True
        self.field_title.set(field["label"])
        value = self.review_values.get(field["name"], "")
        self.entry.pack_forget()
        self.choice.pack_forget()
        if field["type"] == "choice":
            self._choice_codes = {f'{label} ({code})': code for code, label in field["choices"].items()}
            self.choice.configure(values=[""] + list(self._choice_codes), state="readonly" if self.snapshot.get("profile") == "pace-auto-v1" else "normal")
            self.value_var.set(next((label for label, code in self._choice_codes.items() if code == value), value))
            self.choice.pack(fill="x", pady=4, **({"before": self.field_detail_label} if hasattr(self, "field_detail_label") else {}))
        else:
            self.value_var.set(value)
            self.entry.pack(fill="x", pady=4, **({"before": self.field_detail_label} if hasattr(self, "field_detail_label") else {}))
        self.confirm_var.set(field["name"] in self.review_confirmed)
        errors = validate_values(self.snapshot["schema"], self.review_values, self._record()) if self._record() else {}
        detail = self._unsupported_pace_layout_message(self._record()) or errors.get(field["name"], f'{field["name"]} · {field["type"]}' + (" · required" if field["required"] else " · optional"))
        if field["required"] and not value and self._record() and field["name"] in self._record().get("sourceContext", {}).get("unansweredFields", []):
            detail = "Required question has no marked source answer. Confirm the source blank to retain missing data."
        if not value and self._record() and field["name"] in self._record().get("sourceContext", {}).get("unreadFields", []):
            detail = "QwikCap could not read this answer. Look at the page and enter it. Confirm it as blank only if the page is blank."
        if self.snapshot.get("profile") and field["name"] == "document_id" and field["name"] not in errors:
            detail = "Derived source reference; no PDF region. Review identity fields separately."
        self.field_detail.set(detail)
        if hasattr(self, "field_detail_label"):
            self.field_detail_label.configure(style="Error.TLabel" if field["name"] in errors or "no marked source answer" in detail or "could not read this answer" in detail else "Small.TLabel")
        self._rendering = False
        self._refresh_presentation()

    def _value_changed(self, *_):
        if self._rendering or self.busy or not self._record() or not self.selected_field:
            return
        field = next(f for f in self.snapshot["schema"] if f["name"] == self.selected_field)
        value = self.value_var.get()
        if field["type"] == "choice":
            value = getattr(self, "_choice_codes", {}).get(value, value)
        if self.review_values.get(field["name"]) != value:
            self.review_values[field["name"]] = value
            self.review_confirmed.discard(field["name"])
            self.confirm_var.set(False)
            self.editor_dirty = True
            self.field_tree.set(field["name"], "value", self._display_value(field, value))
            self.field_tree.set(field["name"], "flag", "Edited")
            self.field_tree.set(field["name"], "check", "")
            self.field_tree.item(field["name"], tags=("attention",))
            self.queue_tree.set(self.selected_record, "state", "Draft" if self.snapshot.get("profile") == "neurology-training-v1" else "Unsaved draft")
            self.field_detail.set(validate_values(self.snapshot["schema"], self.review_values, self._record()).get(field["name"], "Value changed. Save and confirm it against the source."))
            self.status.set("Unsaved answer edit. Prior approval will be cleared when saved.")
            self._set_export_controls(False)

    def _review_command(self, *, confirm=None, approve=False):
        record = self._record()
        if not record:
            return None
        rid, values = record["id"], dict(self.review_values)
        confirmed = list(self.review_confirmed)
        reviewer = self.reviewer_var.get()
        expected = record["revision"]
        def execute():
            saved = self.session.review_record(rid, values, confirmed, reviewer, False, expected)
            final_confirmed = set(saved["confirmed"])
            if confirm is not None:
                name, checked = confirm
                if checked:
                    final_confirmed.add(name)
                else:
                    final_confirmed.discard(name)
            if confirm is not None or approve:
                return self.session.review_record(rid, saved["values"], list(final_confirmed), reviewer, approve, saved["revision"])
            return saved
        return execute

    def save_review(self, callback=None):
        if self.busy:
            return
        command = self._review_command()
        if command:
            self._submit("Saving review draft", command, callback)

    def _answer_clicked(self, event):
        """Clicking the ✓ cell of the selected answer toggles its confirmation."""
        row = self.field_tree.identify_row(event.y)
        if (self.busy or not row or row != self.selected_field or self.field_tree.identify_column(event.x) != "#4"):
            return
        self.confirm_var.set(not self.confirm_var.get())
        self.confirm_field()

    def _answer_context_menu(self, event):
        row = self.field_tree.identify_row(event.y)
        if not row or self.busy:
            return "break"
        if row != self.selected_field:
            self.field_tree.selection_set(row)
            self._field_selected()
        try:
            self.answer_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.answer_menu.grab_release()
        return "break"

    def confirm_field(self):
        if self.busy or not self._record():
            return
        command = self._review_command(confirm=(self.selected_field, self.confirm_var.get()))
        self._submit("Saving field confirmation", command)

    def approve_record(self):
        if self.busy or not self._record():
            return
        self._submit("Approving reviewed document", self._review_command(approve=True))

    def _needs_draft_save(self):
        if self._draft_unsent:
            return True
        reviewer_dirty = self._record() is not None and self.reviewer_var.get() != self.snapshot.get("reviewer", "")
        return bool(self.editor_dirty or reviewer_dirty)

    def _with_draft(self, action):
        if self._draft_unsent:
            self._persist_design(lambda: self._with_draft(action))
            return
        if self.busy:
            return
        reviewer_dirty = self._record() is not None and self.reviewer_var.get() != self.snapshot.get("reviewer", "")
        if self.editor_dirty or reviewer_dirty:
            self.save_review(lambda _: action())
        else:
            action()

    def _preview_resize(self, _event=None):
        if self._resize_after:
            self.root.after_cancel(self._resize_after)
        self._resize_after = self.root.after(130, self._render_page)

    def _wheel(self, event):
        return self._source_wheel(event, self.canvas,
                                  lambda factor, anchor: self.change_zoom(factor, anchor, mouse=True))

    def _source_wheel(self, event, canvas, zoom):
        if getattr(event, "num", None) not in (4, 5) and not getattr(event, "delta", 0):
            return "break"
        direction = -1 if getattr(event, "num", None) == 4 or getattr(event, "delta", 0) > 0 else 1
        aqua = self.root.tk.call("tk", "windowingsystem") == "aqua"
        modifier = 8 if aqua else 4
        if event.state & modifier:
            zoom(1.25 if direction < 0 else .8, (event.x, event.y))
        elif event.state & 1:
            canvas.xview_scroll(direction * (1 if aqua else 3), "units")
        else:
            canvas.yview_scroll(direction * (1 if aqua else 3), "units")
        return "break"

    def _preview_double_click(self, event):
        self.change_zoom(.8 if event.state & 1 else 1.25, (event.x, event.y), mouse=True)
        return "break"

    def _preview_hint(self, _event):
        # Keep a "camera pages waiting" message in view rather than replacing it with the tip.
        if not self.design_tool and not self.busy and not getattr(self, "_capture_queue", None):
            self.status.set("Double-click to zoom; Shift-double-click to zoom out. Command-wheel (Mac) or Ctrl-wheel (Windows) zooms at the pointer. Scroll to move; Shift-scroll moves sideways.")

    @staticmethod
    def _view_origin(canvas):
        return canvas.canvasx(0), canvas.canvasy(0)

    @staticmethod
    def _position_view(canvas, viewport, origin):
        width, height = viewport.content_size
        canvas.xview_moveto(max(0, origin[0]) / width)
        canvas.yview_moveto(max(0, origin[1]) / height)

    def change_page(self, delta):
        self._reset_gesture()
        record = self._record()
        if record and record.get("pages"):
            self.page = max(1, min(len(record["pages"]), self.page + delta))
            self._render_page()

    def scroll_source(self, delta):
        record = self._record()
        if record:
            source = self.canvas if record.get("pages") else self.source_text
            source.yview_scroll(delta, "pages")

    def change_zoom(self, factor, anchor=None, *, mouse=False):
        if mouse and (self.design_tool or self.design_start):
            return
        if not self.display_size:
            return
        self._reset_gesture()
        origin = self.viewport.resize((self.canvas.winfo_width(), self.canvas.winfo_height()), self._view_origin(self.canvas))
        anchor = anchor or tuple(value / 2 for value in self.viewport.viewport_size)
        self._render_page(origin=self.viewport.zoom(factor, anchor, origin))

    def fit_page(self):
        self._reset_gesture()
        if self.display_size:
            origin = self.viewport.resize((self.canvas.winfo_width(), self.canvas.winfo_height()), self._view_origin(self.canvas))
            self._render_page(origin=self.viewport.fit(origin))

    def enlarge_source(self):
        record = self._record()
        path = record.get("pagePaths", {}).get(str(self.page)) if record else None
        if path:
            self._show_pace_source_page(path, f'{record["filename"]} · page {self.page}', self.root)

    def _render_page(self, *, origin=None):
        if self._resize_after:
            self.root.after_cancel(self._resize_after)
        self._resize_after = None
        previous_origin = self._view_origin(self.canvas)
        self.canvas.delete("all")
        self._reset_gesture()
        self.display_size = None
        self.photo = None
        record = self._record()
        self.bundle_sources_button.grid() if getattr(self, "advanced_var", None) is not None and self.advanced_var.get() and record and record.get("bundleSources") else self.bundle_sources_button.grid_remove()
        self.source_text.grid_remove()
        self.canvas.grid()
        self.page_yscroll.configure(command=self.canvas.yview)
        self.page_xscroll.configure(command=self.canvas.xview)
        if not record:
            self.record_title.set("Source document")
            self.record_context_label.grid_remove()
            self.page_label.set("No document selected")
            self.source_issues.set("")
            self.canvas.create_text(max(140, self.canvas.winfo_width() / 2), 150, text="Import a form to review its source here.", fill=MUTED, font=("Helvetica Neue", 13), width=300)
            return
        self.record_title.set(record["filename"])
        if record.get("bundleSources"):
            sources = record["bundleSources"]
            source = next((item for item in sources if item["firstPage"] <= self.page <= item["lastPage"]), None)
            detail = "Page 1 is the operator-entered ID cover. Original PDFs follow in the confirmed order."
            if source:
                detail = f'{source["filename"]} · original page {self.page - source["firstPage"] + 1} of {source["pages"]}'
            if self.snapshot.get("profile") == "pace-auto-v1":
                detail = "Page 1 contains the temporary export row ID. Check the stickers on the original source pages." if source is None else detail
                identity = record["values"]
                checked = "Patient group checked" if record.get("paceIdentityConfirmed") else "Check patient group before approval"
                self.record_context.set(f'MRN {identity.get("mrn", "")} · {identity.get("patient_first", "")} {identity.get("patient_last", "")} · DOB {identity.get("patient_dob", "")}\n{checked} · Export ID {identity.get("record_id", "")} · {detail}')
            else:
                self.record_context.set(f'Study record ID {record.get("bundleRecordId", "")} · {len(sources)} source PDFs · one patient row\n{detail}')
            self.record_context_label.grid()
        elif self.snapshot.get("profile") == "neurology-training-v1":
            values = self.review_values
            self.record_context.set(f'MRN {values.get("patient_mrn", "")} · {values.get("patient_name", "")} · DOB {values.get("patient_dob", "")}\n{values.get("instrument_family", "")} · form date {values.get("form_date", "")}')
            self.record_context_label.grid()
        else:
            self.record_context_label.grid_remove()
        issues = list(dict.fromkeys(record.get("formTypeIssues", []) + record.get("issues", []) + record.get("groupConflicts", []) + record.get("profileBlockingIssues", [])))
        self.source_issues.set(self._unsupported_pace_layout_message(record) or "\n".join(issues))
        pages = record.get("pages", [])
        if not pages:
            self.canvas.grid_remove()
            self.source_text.grid(row=0, column=0, sticky="nsew")
            self.page_yscroll.configure(command=self.source_text.yview)
            self.page_xscroll.configure(command=self.source_text.xview)
            self.source_text.configure(state="normal")
            self.source_text.delete("1.0", "end")
            self.source_text.insert("1.0", record.get("sourceText", "No text preview available."))
            self.source_text.configure(state="disabled")
            self.page_label.set("Text source")
            return
        self.page = max(1, min(len(pages), self.page))
        path = record.get("pagePaths", {}).get(str(self.page))
        if not path:
            self.page_label.set("Page preview unavailable")
            return
        try:
            with Image.open(path) as source:
                key = (record["id"], self.page, path)
                changed_page = key != self._preview_key
                if self._preview_key is None or key[0] != self._preview_key[0]:
                    self.viewport.fit_width = True
                self.viewport.source_size = source.size
                resized_origin = self.viewport.resize((self.canvas.winfo_width(), self.canvas.winfo_height()), previous_origin)
                if origin is None:
                    origin = (0, 0) if changed_page else resized_origin
                self._preview_key = key
                display = source.resize(self.viewport.image_size, Image.Resampling.LANCZOS)
            self.photo = ImageTk.PhotoImage(display, master=self.root)
            self.display_size = (display.width, display.height)
            self.canvas.create_image(self.viewport.margin, self.viewport.margin, image=self.photo, anchor="nw")
            self.canvas.configure(scrollregion=(0, 0, *self.viewport.content_size))
            self._position_view(self.canvas, self.viewport, origin)
            self.page_label.set(f"Page {self.page} / {len(pages)} · {round(self.viewport.scale * 100)}%")
            if self.design_draft is not None:
                for field in self.design_draft["fields"]:
                    region = field.get("region")
                    if region and region["page"] == self.page:
                        selected = field["id"] == self.design_selected
                        self.canvas.create_rectangle(*self.viewport.rectangle(region), outline="#d16a18" if selected else "#147d9b", width=3 if selected else 2)
                return
            field = next((f for f in self.snapshot["schema"] if f["name"] == self.selected_field), {})
            evidence = record.get("evidence", {}).get(self.selected_field, {})
            region = evidence.get("region") or field.get("region")
            page = evidence.get("page") or (region or {}).get("page")
            if region and page == self.page:
                self.canvas.create_rectangle(*self.viewport.rectangle(region), outline="#147d9b", width=3)
        except (OSError, ValueError, tk.TclError):
            self.page_label.set("Page preview unavailable")

    def import_forms(self):
        if self.busy:
            return
        auto = self.snapshot.get("profile") == "pace-auto-v1"
        paths = filedialog.askopenfilenames(parent=self.root, title="Add patient PDFs" if auto else "Import forms", filetypes=[("PDF documents", "*.pdf")] if auto else [("Forms", "*.pdf *.png *.jpg *.jpeg *.tif *.tiff *.txt"), ("All files", "*")])
        if paths:
            self._with_draft(lambda: self._import_paths(paths))

    def capture_from_camera(self):
        if self.closing or not self.camera_available:
            return
        if self.capture_window is not None and self.capture_window.alive:
            self.capture_window.lift()
            return
        from capture_window import CaptureWindow
        self.capture_window = CaptureWindow(self.root, self._add_captured_pdf, on_close=self._capture_window_closed)

    def _camera_open(self):
        window = getattr(self, "capture_window", None)
        return window is not None and getattr(window, "alive", False)

    def _camera_active(self):
        return self._camera_open() or bool(getattr(self, "_capture_queue", None))

    def _capture_window_closed(self):
        """When scanning stops, offer the patient groups that are waiting to be checked."""
        if (not self.busy and not self.closing and not getattr(self, "_capture_queue", None)
                and self.snapshot.get("pendingPatientGroups")):
            self.show_pace_groups()

    def _add_captured_pdf(self, path, cleanup):
        """Accept one camera patient as a PDF; ``cleanup`` deletes it once read.

        Patients wait in line while the app is busy or a patient-group check is open, then
        everything waiting is read together and added to the patient groups to check.
        """
        if self.closing:
            return False
        queue_ = getattr(self, "_capture_queue", None)
        if queue_ is None:
            queue_ = []
            self._capture_queue = queue_
        queue_.append((path, cleanup))
        self._capture_draft_tried = False
        if self.busy or self._groups_dialog_open():
            self.status.set(f"Camera pages queued for review ({len(queue_)} waiting)")
        else:
            self._start_next_queued_capture()
            if not self.busy and queue_:
                self.status.set(f"Camera pages queued for review ({len(queue_)} waiting). Save or undo your edits so they can be read.")
        return True

    def _groups_dialog_open(self):
        dialog = getattr(self, "patient_groups_dialog", None)
        try:
            return dialog is not None and bool(dialog.winfo_exists())
        except tk.TclError:
            return False

    def _start_next_queued_capture(self):
        queue_ = getattr(self, "_capture_queue", None)
        if not queue_ or self.busy or self.closing or self._groups_dialog_open():
            return
        if self._needs_draft_save():
            if getattr(self, "_capture_draft_tried", False):
                return
            self._capture_draft_tried = True
        else:
            self._capture_draft_tried = False
        self._with_draft(self._import_queued_captures)

    def _import_queued_captures(self):
        queue_ = getattr(self, "_capture_queue", None)
        if not queue_ or self.busy or self.closing or self._groups_dialog_open():
            return
        self._capture_draft_tried = False
        if self.snapshot.get("profile") == "pace-auto-v1":
            waiting = list(queue_)
            queue_.clear()
        else:
            waiting = [queue_.pop(0)]
        paths = [path for path, _cleanup in waiting]

        def cleanup():
            for _path, remove in waiting:
                if remove is not None:
                    try:
                        remove()
                    except Exception:
                        pass
        self._import_paths(paths, cleanup=cleanup, from_camera=True)

    def _discard_capture_queue(self):
        queue_ = getattr(self, "_capture_queue", None)
        if not queue_:
            return
        pending = list(queue_)
        queue_.clear()
        for _path, cleanup in pending:
            if cleanup is not None:
                try:
                    cleanup()
                except Exception:
                    pass

    def combine_patient_pdfs(self):
        if self.busy:
            return
        if self.snapshot.get("profile") == "pace-auto-v1":
            self.import_forms()
            return
        if self.bundle_dialog is not None and self.bundle_dialog.winfo_exists():
            self.bundle_dialog.lift()
            return
        ordinary_records = any(not record.get("bundleSources") for record in self.snapshot["records"])
        if ordinary_records or self.snapshot["schema"] and not self.snapshot.get("formType") and not is_patient_profile(self.snapshot["schema"]):
            messagebox.showinfo("Start a patient bundle project", "Save this project, then choose File > New project before combining patient PDFs. A patient bundle can also be added to a project using a compatible saved bundle extraction type.", parent=self.root)
            return
        paths = filedialog.askopenfilenames(parent=self.root, title="Choose this patient's PDFs in source order", filetypes=[("PDF documents", "*.pdf")])
        if paths:
            self._open_patient_bundle_dialog(paths)

    def _open_patient_bundle_dialog(self, paths):
        self.bundle_paths = list(paths)
        dialog = self.bundle_dialog = tk.Toplevel(self.root)
        dialog.title("Combine patient PDFs")
        dialog.geometry("850x570")
        dialog.minsize(700, 510)
        dialog.transient(self.root)
        dialog.protocol("WM_DELETE_WINDOW", self._close_patient_bundle_dialog)
        dialog.bind("<Escape>", lambda _event: self._close_patient_bundle_dialog())
        frame = ttk.Frame(dialog, padding=18)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1)
        ttk.Label(frame, text="One patient, one reviewed spreadsheet row", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        if self.snapshot.get("profile") == "sih-clinic-v1":
            guidance = "Include this patient's registration. Enter its printed Research Study ID; the clinic reader verifies each source's MRN, name and birth date against registration."
        else:
            guidance = "Enter the study record ID yourself. The PACE reader checks printed identities and blocks conflicting sources." if self.snapshot.get("profile") == "pace-printed-v1" else f"Enter the study record ID yourself. {PRODUCT_NAME} does not match patient identities automatically."
        ttk.Label(frame, text=guidance + " The ID cover is page 1; the original PDFs follow in the order below.", style="Small.TLabel", wraplength=790).grid(row=1, column=0, sticky="ew", pady=(8, 10))
        identifier = ttk.Frame(frame)
        identifier.grid(row=2, column=0, sticky="ew", pady=(0, 12))
        identifier.columnconfigure(1, weight=1)
        ttk.Label(identifier, text="Study record_id").grid(row=0, column=0, padx=(0, 10))
        self.bundle_record_id = tk.StringVar()
        record_entry = ttk.Entry(identifier, textvariable=self.bundle_record_id)
        record_entry.grid(row=0, column=1, sticky="ew")
        source_frame, self.bundle_tree = self._tree(frame, ("order", "file"), ("Order", "Source PDF"), (70, 640), 6)
        source_frame.grid(row=3, column=0, sticky="nsew")
        order_actions = ttk.Frame(frame)
        order_actions.grid(row=4, column=0, sticky="ew", pady=(6, 10))
        ttk.Button(order_actions, text="Move selected PDF up", command=lambda: self._move_bundle_source(-1)).pack(side="left")
        ttk.Button(order_actions, text="Move selected PDF down", command=lambda: self._move_bundle_source(1)).pack(side="left", padx=6)
        ttk.Label(order_actions, text="Up to 16 PDFs, 12 MiB originals total, 32 pages including the cover.", style="Small.TLabel", wraplength=330).pack(side="right")
        self.bundle_confirmation = tk.BooleanVar(value=False)
        self.bundle_record_id.trace_add("write", lambda *_args: self.bundle_confirmation.set(False))
        ttk.Checkbutton(frame, text="I verified every PDF is for this patient and this is the intended source order.", variable=self.bundle_confirmation).grid(row=5, column=0, sticky="w", pady=(0, 8))
        self.bundle_error = tk.StringVar()
        ttk.Label(frame, textvariable=self.bundle_error, style="Error.TLabel", wraplength=790).grid(row=6, column=0, sticky="ew", pady=(0, 6))
        actions = ttk.Frame(frame)
        actions.grid(row=7, column=0, sticky="e")
        ttk.Button(actions, text="Cancel", command=self._close_patient_bundle_dialog).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Combine into one patient row", command=self._submit_patient_bundle).pack(side="left")
        dialog.bind("<Return>", lambda _event: self._submit_patient_bundle())
        self._refresh_bundle_sources(0)
        dialog.grab_set()
        dialog.after_idle(record_entry.focus_set)

    def _close_patient_bundle_dialog(self):
        if self.bundle_dialog is not None:
            self.bundle_dialog.destroy()
            self.bundle_dialog = None

    def _refresh_bundle_sources(self, selected):
        self.bundle_tree.delete(*self.bundle_tree.get_children())
        for index, path in enumerate(self.bundle_paths):
            self.bundle_tree.insert("", "end", iid=f"source{index}", values=(index + 1, Path(path).name))
        if self.bundle_paths:
            self.bundle_tree.selection_set(f"source{selected}")

    def _move_bundle_source(self, direction):
        selected = self.bundle_tree.selection()
        if not selected:
            return
        index = int(selected[0].removeprefix("source"))
        target = index + direction
        if 0 <= target < len(self.bundle_paths):
            self.bundle_paths[index], self.bundle_paths[target] = self.bundle_paths[target], self.bundle_paths[index]
            self.bundle_confirmation.set(False)
            self._refresh_bundle_sources(target)

    def _submit_patient_bundle(self):
        if self.busy or self.bundle_dialog is None:
            return
        record_id = self.bundle_record_id.get()
        if not record_id.strip():
            self.bundle_error.set("Enter this patient's study record_id.")
            return
        if not self.bundle_confirmation.get():
            self.bundle_error.set("Verify the same patient and source order, then check the confirmation box.")
            return
        paths = tuple(self.bundle_paths)
        self._close_patient_bundle_dialog()
        def complete(record):
            self._select_record(record["id"])
            self.page = 1
            self.show_tab(0)
            self._render_page()
            self.status.set("Patient bundle loaded. Verify the operator ID cover and every extracted answer before approving this patient row.")
        self._with_draft(lambda: self._submit("Combining and processing patient PDFs", lambda: self.session.add_patient_bundle(paths, record_id, confirmed_same_patient=True), complete))

    def show_correction_report(self):
        """How often reviewers changed each kind of answer, from this computer's correction log."""
        path = self.session.review_log_path
        try:
            summary = review_log.summarize(review_log.load(path) if path else [])
        except (OSError, UnicodeError) as exc:
            messagebox.showerror("Correction report", f"The correction log could not be read: {exc}", parent=self.root)
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Correction report")
        dialog.transient(self.root)
        dialog.geometry("720x560")
        body = ttk.Frame(dialog, padding=14)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(3, weight=1)
        where = str(path) if path else "not in use. Logging is off in this window."
        ttk.Label(body, text=f"{summary['patients']} approved patients · {summary['answers']} answers logged",
                  style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        verdict = ttk.Label(body, text=summary["verdict"], wraplength=680, justify="left")
        verdict.grid(row=1, column=0, sticky="ew", pady=(6, 10))
        ttk.Label(body, text="Answers kept or changed by reviewers, by highlight shown when the patient was read",
                  style="Small.TLabel").grid(row=2, column=0, sticky="w")
        frame, tree = self._tree(body, ("item", "form", "answers", "changed", "rate"),
                                 ("Highlight / field", "Form", "Answers", "Changed", "% changed"), (220, 160, 80, 80, 90), height=14)
        frame.grid(row=3, column=0, sticky="nsew", pady=(4, 8))
        def percent(row):
            return f"{row['rate']:.1%}" if row["answers"] else ""
        highlights = tree.insert("", "end", text="", values=("By highlight", "", "", "", ""), open=True)
        for row in summary["byHighlight"]:
            tree.insert(highlights, "end", values=("  " + row["highlight"], "", row["answers"], row["changed"], percent(row)))
        missed = tree.insert("", "end", values=("Changed with no highlight", "", "", "", ""), open=True)
        for row in summary["missed"]:
            tree.insert(missed, "end", values=("  " + row["field"], row["instrument"], row["answers"], row["changed"], percent(row)))
        if not summary["missed"]:
            tree.insert(missed, "end", values=("  None so far", "", "", "", ""))
        forms = tree.insert("", "end", values=("Unhighlighted answers by form", "", "", "", ""), open=True)
        for row in summary["byForm"]:
            plain = row["unhighlighted"]
            tree.insert(forms, "end", values=("  " + row["instrument"], "", plain["answers"], plain["changed"], percent(plain)))
        tree.configure(show="tree headings")
        tree.column("#0", width=18, stretch=False)
        ttk.Label(body, text="Log file, on this computer only. Patient MRN, name and birth date are never stored; other answers are, "
                  "so keep it under the same rules as patient files: " + where,
                  style="Small.TLabel", wraplength=680, justify="left").grid(row=4, column=0, sticky="w")
        buttons = ttk.Frame(body)
        buttons.grid(row=5, column=0, sticky="e", pady=(10, 0))
        def save_csv():
            target = filedialog.asksaveasfilename(parent=dialog, title="Save correction report", defaultextension=".csv",
                                                  initialfile="correction-report.csv", filetypes=[("CSV", "*.csv")])
            if target:
                try:
                    Path(target).write_text(review_log.report_csv(summary), encoding="utf-8")
                except OSError as exc:
                    messagebox.showerror("Correction report", str(exc), parent=dialog)
        ttk.Button(buttons, text="Save as CSV…", command=save_csv, state="normal" if summary["answers"] else "disabled").pack(side="left")
        ttk.Button(buttons, text="Close", command=dialog.destroy).pack(side="left", padx=(8, 0))
        self.correction_report = (dialog, tree, verdict)

    def show_bundle_sources(self):
        record = self._record()
        sources = record.get("bundleSources", []) if record else []
        if not sources:
            self.status.set("Select a combined patient PDF bundle to inspect its original sources.")
            return
        if self.snapshot.get("profile") == "pace-auto-v1":
            lines = [f'Temporary export record_id: {record.get("bundleRecordId", "")}', "Page 1 is the temporary row-ID cover for a new REDCap record.", "MRN and source stickers establish the patient group. The export ID is separate.", ""]
        else:
            lines = [f'Study record_id: {record.get("bundleRecordId", "")}', "Page 1 is the operator-entered ID cover.", "The operator confirmed these PDFs belong to one patient, in this order.", ""]
        for index, source in enumerate(sources, 1):
            lines.extend([f'{index}. {source["filename"]}', f'Bundle pages {source["firstPage"]} through {source["lastPage"]} · {source["pages"]} original pages', "SHA-256: " + source["sha256"], ""])
        messagebox.showinfo("Patient bundle sources", "\n".join(lines), parent=self.root)

    def _import_paths(self, paths, cleanup=None, from_camera=False):
        def guarded(call):
            # A temporary source (a camera capture) is removed as soon as the import has read it.
            if cleanup is None:
                return call
            def run():
                try:
                    return call()
                finally:
                    cleanup()
            return run
        if self.snapshot.get("profile") == "pace-auto-v1":
            def complete_pace(result):
                if result.get("failed"):
                    lines = [f'{failure["filename"]}: {failure["error"]}' for failure in result["failed"]]
                    messagebox.showwarning("PDF import summary", "\n".join(lines), parent=self.root)
                pending = self.snapshot.get("pendingPatientGroups")
                if pending and from_camera and self._camera_active():
                    # Keep scanning: the check opens when the camera window closes, or from the button.
                    count = len(pending)
                    self.status.set(f"{count} patient{'s' if count != 1 else ''} read and ready to check. "
                                    "Keep scanning, or choose Check patient groups.")
                elif pending:
                    self.show_pace_groups()
                else:
                    self.status.set("No patient groups are ready. Check the PDF import summary and use a smaller batch if needed.")
            importer = (lambda: self.session.import_pace_documents(paths, merge=True)) if from_camera else (lambda: self.session.import_pace_documents(paths))
            if not self._submit("Reading camera pages and proposing patient groups" if from_camera else "Reading PDFs and proposing patient groups",
                                guarded(importer), complete_pace) and cleanup:
                cleanup()
            return
        operation_id = self._operation_id + 1
        def progress(current, total):
            self.events.put(("progress", operation_id, current, total))
        def complete(result):
            if result["failed"]:
                lines = [f'{failure["filename"]}: {failure["error"]}' for failure in result["failed"]]
                messagebox.showwarning("Import summary", f'Imported {len(result["added"])} document(s).\n\n' + "\n".join(lines), parent=self.root)
            else:
                self.status.set(f'Imported {len(result["added"])} document(s). Review every answer against the source.')
        if not self._submit("Processing forms", guarded(lambda: self.session.import_documents(paths, progress)), complete) and cleanup:
            cleanup()

    def import_example(self):
        self._with_draft(lambda: self._import_paths([ROOT / "samples/practice-01-text.pdf"]))

    def use_pace_auto_profile(self):
        if self.busy or self.closing:
            return
        if self._confirm_schema_change():
            self._with_draft(lambda: self._submit("Preparing automatic PACE review", self.session.use_pace_auto_profile))

    def show_pace_groups(self):
        groups = self.snapshot.get("pendingPatientGroups", [])
        if self.busy or not groups:
            return
        if self.patient_groups_dialog is not None and self.patient_groups_dialog.winfo_exists():
            self.patient_groups_dialog.lift()
            return
        dialog = self.patient_groups_dialog = tk.Toplevel(self.root)
        dialog.title("Check patient groups")
        dialog.geometry("1120x800")
        dialog.minsize(900, 660)
        dialog.transient(self.root)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1)
        ttk.Label(frame, text="Check patient groups", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(frame, text="MRN groups these PDFs. Check the sticker on every source. Names and birth dates must agree. Conflicts and repeated assessments stay blocked. Answers a scan did not show clearly are filled in during review.",
                  style="Small.TLabel", wraplength=1040).grid(row=1, column=0, sticky="ew", pady=(6, 10))
        listing, tree = self._tree(frame, ("mrn", "name", "dob", "sources", "state"),
            ("Exact MRN", "Patient name", "Birth date", "PDFs", "Check"), (160, 245, 120, 65, 150), 4)
        listing.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        for group in groups:
            tree.insert("", "end", iid=group["id"], values=(group.get("mrn", ""),
                " ".join(value for value in (group.get("firstName", ""), group.get("lastName", "")) if value),
                group.get("dob", ""), group.get("sourceCount", len(group.get("filenames", []))),
                "Blocked" if group.get("issues") else "Needs check"))
        body = ttk.Panedwindow(frame, orient="horizontal")
        body.grid(row=3, column=0, sticky="nsew")
        detail = ttk.Frame(body, padding=(0, 0, 12, 0))
        preview = ttk.Frame(body)
        body.add(detail, weight=2)
        body.add(preview, weight=3)
        detail.columnconfigure(0, weight=1)
        detail.rowconfigure(0, weight=1)
        text = tk.Text(detail, width=34, height=8, wrap="word", relief="flat", state="disabled")
        text.grid(row=0, column=0, sticky="nsew")
        details_scroll = ttk.Scrollbar(detail, orient="vertical", command=text.yview)
        details_scroll.grid(row=0, column=1, sticky="ns")
        text.configure(yscrollcommand=details_scroll.set)
        preview.columnconfigure(0, weight=1)
        preview.rowconfigure(1, weight=1)
        page_label = tk.StringVar(value="Select a patient group")
        controls = ttk.Frame(preview)
        controls.grid(row=0, column=0, sticky="ew", pady=(0, 5))
        canvas = tk.Canvas(preview, background="#e9ecf0", width=480, height=350, highlightthickness=0)
        canvas.grid(row=1, column=0, sticky="nsew")
        preview_scroll = ttk.Scrollbar(preview, orient="vertical", command=canvas.yview)
        preview_scroll.grid(row=1, column=1, sticky="ns")
        canvas.configure(yscrollcommand=preview_scroll.set)
        canvas.bind("<MouseWheel>", lambda event: canvas.yview_scroll(-1 if event.delta > 0 else 1, "units"))
        preview_state = {"pages": [], "index": 0, "photo": None}
        checked, selected = set(), {"id": None}
        confirmed = tk.BooleanVar(value=False)
        error = tk.StringVar()

        def render_preview(delta=0):
            pages = preview_state["pages"]
            canvas.delete("all")
            if not pages:
                page_label.set("No source preview available")
                canvas.create_text(230, 100, text="Source preview unavailable. Do not confirm a group until its original PDFs have been checked.", width=380)
                return
            preview_state["index"] = max(0, min(len(pages) - 1, preview_state["index"] + delta))
            filename, page = pages[preview_state["index"]]
            page_label.set(f'{filename} · page {page.get("page", "")} · {preview_state["index"] + 1}/{len(pages)}')
            path = page.get("previewPath")
            try:
                with Image.open(path) as image:
                    # Fit the page width so sticker text is legible; scroll for the rest of the page.
                    width = max(280, canvas.winfo_width() - 12)
                    height = max(1, round(image.height * width / image.width))
                    preview_state["photo"] = ImageTk.PhotoImage(image.resize((width, height), Image.Resampling.LANCZOS), master=self.root)
                canvas.create_image(6, 6, anchor="nw", image=preview_state["photo"])
                canvas.configure(scrollregion=(0, 0, width + 12, height + 12))
                if delta:
                    canvas.yview_moveto(0)
            except (OSError, TypeError, ValueError, tk.TclError):
                canvas.create_text(230, 100, text="This source page could not be previewed. Check its original PDF before confirming.", width=380)

        ttk.Button(controls, text="‹", width=3, command=lambda: render_preview(-1)).pack(side="left")
        ttk.Button(controls, text="›", width=3, command=lambda: render_preview(1)).pack(side="left", padx=4)
        def enlarge_preview():
            pages = preview_state["pages"]
            if pages:
                filename, page = pages[preview_state["index"]]
                self._show_pace_source_page(page.get("previewPath"), filename, dialog)
        ttk.Button(controls, text="Enlarge page…", command=enlarge_preview).pack(side="right")
        ttk.Label(controls, textvariable=page_label, style="Small.TLabel", wraplength=380).pack(side="left", fill="x", expand=True)
        check = ttk.Checkbutton(frame, text="I checked every source sticker and verified that these PDFs belong to this patient.", variable=confirmed)
        check.grid(row=4, column=0, sticky="w", pady=(10, 5))
        ttk.Label(frame, textvariable=error, style="Error.TLabel", wraplength=1030).grid(row=5, column=0, sticky="ew")
        ttk.Label(frame, text="Each checked group becomes one patient row. New records receive a temporary export ID separate from MRN. REDCap can renumber new records during import. Process large collections in small batches within the 20 MiB session limit.",
                  style="Small.TLabel", wraplength=1040).grid(row=6, column=0, sticky="ew", pady=(7, 10))
        actions = ttk.Frame(frame)
        actions.grid(row=7, column=0, sticky="ew")

        def close(cancel=False):
            self.patient_groups_dialog = None
            preview_state["photo"] = None
            dialog.destroy()
            if cancel:
                self._submit("Discarding proposed patient groups", self.session.cancel_pace_import)

        def selected_group(_event=None):
            selection = tree.selection()
            group = next((item for item in groups if selection and item["id"] == selection[0]), None)
            if group is None:
                return
            selected["id"] = group["id"]
            confirmed.set(group["id"] in checked)
            check.state(["disabled"] if group.get("issues") else ["!disabled"])
            lines = [f'MRN {group.get("mrn", "")}',
                " ".join(value for value in (group.get("firstName", ""), group.get("lastName", "")) if value),
                f'Birth date {group.get("dob", "")}', "", "Sources:", *group.get("filenames", []),
                "", "Recognized instruments:", *group.get("instruments", [])]
            if group.get("issues"):
                lines += ["", "Blocked because:", *group["issues"]]
            if group.get("reviewIssues"):
                lines += ["", "To fill in or check during review:", *group["reviewIssues"]]
            text.configure(state="normal")
            text.delete("1.0", "end")
            text.insert("1.0", "\n".join(lines))
            text.configure(state="disabled")
            preview_state["pages"] = [(source.get("filename", "Source"), page) for source in group.get("sources", []) for page in source.get("pages", [])]
            preview_state["index"] = 0
            render_preview()
            error.set("Resolve the reported source issues before this group can be added." if group.get("issues") else "")

        def mark_checked():
            group = next((item for item in groups if item["id"] == selected["id"]), None)
            if group is None or group.get("issues"):
                return
            if not confirmed.get():
                error.set("Check every source sticker, then select the verification checkbox.")
                return
            checked.add(group["id"])
            tree.set(group["id"], "state", "Checked")
            error.set(f"{len(checked)} patient group(s) checked. Check the next group or add the checked patients.")

        def verification_changed():
            if not confirmed.get() and selected["id"] in checked:
                checked.remove(selected["id"])
                tree.set(selected["id"], "state", "Needs check")

        check.configure(command=verification_changed)

        def add_checked():
            if not checked:
                error.set("Check at least one patient group before continuing.")
                return
            group_ids = [group["id"] for group in groups if group["id"] in checked]
            close()
            def complete(result):
                failures = result.get("failed", [])
                if failures:
                    messagebox.showwarning("Patient group summary", "\n".join(str(item.get("error", item)) for item in failures), parent=self.root)
                self.status.set(f'{len(result.get("added", []))} patient row(s) added. Confirm each answer against its source before approval.')
                if self.snapshot.get("pendingPatientGroups"):
                    self.show_pace_groups()
            self._submit("Preparing checked patient rows", lambda: self.session.confirm_pace_groups(group_ids, confirmed_identity=True), complete)

        ttk.Button(actions, text="Discard proposed groups", command=lambda: close(True)).pack(side="left")
        ttk.Button(actions, text="Check patient group", command=mark_checked).pack(side="left", padx=6)
        ttk.Button(actions, text="Add checked patients", command=add_checked).pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", lambda: close())
        dialog.bind("<Escape>", lambda _event: close())
        tree.bind("<<TreeviewSelect>>", selected_group)
        canvas.bind("<Configure>", lambda _event: render_preview())
        tree.selection_set(groups[0]["id"])
        selected_group()

    def _show_pace_source_page(self, path, title, parent):
        try:
            with Image.open(path) as source:
                image = source.copy()
        except (OSError, TypeError, ValueError):
            messagebox.showerror("Source preview", "This source page could not be previewed. Check its original PDF before confirming.", parent=parent)
            return
        dialog = tk.Toplevel(parent)
        dialog.title(title)
        dialog.geometry("1020x800")
        dialog.minsize(560, 420)
        dialog.transient(parent)
        previous_grab = parent.grab_current()
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=10)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        toolbar = ttk.Frame(frame)
        toolbar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        canvas = tk.Canvas(frame, highlightthickness=0, background="#e9ecf0")
        canvas.grid(row=1, column=0, sticky="nsew")
        yscroll = ttk.Scrollbar(frame, orient="vertical", command=canvas.yview)
        yscroll.grid(row=1, column=1, sticky="ns")
        xscroll = ttk.Scrollbar(frame, orient="horizontal", command=canvas.xview)
        xscroll.grid(row=2, column=0, sticky="ew")
        canvas.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        viewport = PreviewViewport(source_size=image.size)
        state = {"photo": None, "after": None, "closed": False}
        percent = tk.StringVar()
        def render(origin=None):
            if state["closed"]:
                return
            if canvas.winfo_width() <= 1 or canvas.winfo_height() <= 1:
                return
            if state["after"]:
                dialog.after_cancel(state["after"])
            state["after"] = None
            resized_origin = viewport.resize((canvas.winfo_width(), canvas.winfo_height()), self._view_origin(canvas))
            resized = image.resize(viewport.image_size, Image.Resampling.LANCZOS)
            state["photo"] = ImageTk.PhotoImage(resized, master=self.root)
            canvas.delete("all")
            canvas.create_image(viewport.margin, viewport.margin, anchor="nw", image=state["photo"])
            canvas.configure(scrollregion=(0, 0, *viewport.content_size))
            self._position_view(canvas, viewport, resized_origin if origin is None else origin)
            percent.set(f"{round(viewport.scale * 100)}%")
        def zoom(factor, anchor=None):
            origin = viewport.resize((canvas.winfo_width(), canvas.winfo_height()), self._view_origin(canvas))
            anchor = anchor or tuple(value / 2 for value in viewport.viewport_size)
            render(viewport.zoom(factor, anchor, origin))
        def fit():
            origin = viewport.resize((canvas.winfo_width(), canvas.winfo_height()), self._view_origin(canvas))
            render(viewport.fit(origin))
        def resized(_event):
            if state["photo"] is None:
                render((0, 0))
                return
            if state["after"]:
                dialog.after_cancel(state["after"])
            state["after"] = dialog.after(130, render)
        def close(_event=None):
            if state["closed"]:
                return
            state["closed"] = True
            if state["after"]:
                dialog.after_cancel(state["after"])
            state["photo"] = None
            image.close()
            if _event is None or _event.type != tk.EventType.Destroy:
                dialog.grab_release()
                dialog.destroy()
            if previous_grab is not None and previous_grab.winfo_exists():
                previous_grab.grab_set()
        ttk.Button(toolbar, text="Fit width", command=fit).pack(side="left")
        ttk.Button(toolbar, text="＋", width=3, command=lambda: zoom(1.25)).pack(side="left", padx=5)
        ttk.Button(toolbar, text="−", width=3, command=lambda: zoom(.8)).pack(side="left")
        ttk.Label(toolbar, textvariable=percent, style="Small.TLabel").pack(side="left", padx=8)
        ttk.Button(toolbar, text="Close preview", command=close).pack(side="right")
        ttk.Label(frame, text="View only · Double-click to zoom in; Shift-double-click to zoom out. Command-wheel (Mac) or Ctrl-wheel (Windows) zooms at the pointer.",
                  style="Small.TLabel", wraplength=900).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        dialog.protocol("WM_DELETE_WINDOW", close)
        dialog.bind("<Escape>", close)
        canvas.bind("<MouseWheel>", lambda event: self._source_wheel(event, canvas, zoom))
        canvas.bind("<Button-4>", lambda event: self._source_wheel(event, canvas, zoom))
        canvas.bind("<Button-5>", lambda event: self._source_wheel(event, canvas, zoom))
        canvas.bind("<Double-Button-1>", lambda event: zoom(.8 if event.state & 1 else 1.25, (event.x, event.y)))
        canvas.bind("<Configure>", resized)
        dialog.bind("<Destroy>", lambda event: close(event) if event.widget is dialog else None)
        dialog.after_idle(lambda: render((0, 0)))
        return dialog

    def check_pace_identity(self):
        if self.busy or self.snapshot.get("profile") != "pace-auto-v1" or not self._record():
            return
        def open_dialog():
            record = self._record()
            record_id = record["id"]
            values = record["values"]
            dialog = tk.Toplevel(self.root)
            dialog.title("Check patient group")
            dialog.geometry("640x390")
            dialog.transient(self.root)
            dialog.grab_set()
            frame = ttk.Frame(dialog, padding=18)
            frame.pack(fill="both", expand=True)
            details = f'MRN {values.get("mrn", "")}\n{values.get("patient_first", "")} {values.get("patient_last", "")}\nBirth date {values.get("patient_dob", "")}\n\n' + "\n".join(item["filename"] for item in record.get("bundleSources", []))
            ttk.Label(frame, text=details, wraplength=590).pack(anchor="w", pady=(0, 12))
            ttk.Label(frame, text=f'Temporary export row ID {values.get("record_id", "")}\nThis ID is separate from MRN. This workflow creates new REDCap records. Select automatic record numbering during REDCap import. Existing-record updates need a separate import using real REDCap IDs.', wraplength=590).pack(anchor="w")
            verified = tk.BooleanVar(value=False)
            ttk.Checkbutton(frame, text="I checked the source stickers and the intended export record ID.", variable=verified).pack(anchor="w", pady=12)
            error = tk.StringVar()
            ttk.Label(frame, textvariable=error, style="Error.TLabel", wraplength=590).pack(anchor="w")
            def apply():
                if not verified.get():
                    error.set("Check the source identity and export ID, then select the verification checkbox.")
                    return
                dialog.destroy()
                self._submit("Confirming patient identity", lambda: self.session.confirm_pace_identity(record_id, confirmed=True))
            buttons = ttk.Frame(frame)
            buttons.pack(fill="x", pady=(10, 0))
            ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="left")
            ttk.Button(buttons, text="Check patient group", command=apply).pack(side="right")
        self._with_draft(open_dialog)

    def use_neurology_profile(self):
        if self.busy or self.closing:
            return
        if self._confirm_schema_change():
            self._with_draft(lambda: self._submit("Reading NEU clinic forms locally", self.session.use_neurology_profile))

    def use_pace_profile(self):
        if self.busy or self.closing:
            return
        if self._confirm_schema_change():
            self._with_draft(lambda: self._submit("Reading PACE printed forms locally", self.session.use_pace_profile))

    def use_sih_clinic_profile(self):
        if self.busy or self.closing:
            return
        if self._confirm_schema_change():
            self._with_draft(lambda: self._submit("Reading SIH clinic forms locally", self.session.use_sih_clinic_profile))

    def remove_document(self):
        if self.busy or not self.selected_record:
            return
        if messagebox.askyesno("Remove document", "Remove the selected document and its review from this project?", parent=self.root):
            rid = self.selected_record
            self._submit("Removing document", lambda: self.session.remove_document(rid))

    def import_dictionary(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(parent=self.root, title="Import categories / REDCap dictionary (replaces current categories)", filetypes=[("Category definitions", "*.csv *.json"), ("All files", "*")])
        if path and self._confirm_schema_change(custom=True):
            self._with_draft(lambda: self._submit("Applying categories and reprocessing sources", lambda: self.session.import_dictionary(path)))

    def _confirm_schema_change(self, custom=False):
        text = "Changing extraction rules replaces the current type draft, reprocesses every document and clears field confirmations, approvals and mapping confirmation."
        if custom and self.snapshot.get("profile"):
            text += " Custom categories leave the current built-in reader. An explicitly marked built-in profile dictionary retains its profile mode."
        return not (self.snapshot["records"] or self.snapshot.get("draft") or self._draft_unsent) or messagebox.askyesno("Reprocess sources", text + " Continue?", parent=self.root)

    def edit_categories(self):
        if self.busy:
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Edit categories")
        dialog.geometry("900x580")
        dialog.transient(self.root)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Your form's categories", style="Heading.TLabel").pack(anchor="w")
        if self.snapshot.get("profile"):
            ttk.Label(frame, text="Applying custom categories leaves the current built-in reader and removes its profile rules.", style="Error.TLabel").pack(anchor="w", pady=(4, 0))
        ttk.Label(frame, text="One line per field: variable_name | Human label | type | required | choices\nTypes: text, date, integer, number, choice. Choices: 1=Yes;0=No. The first field is your required text identifier.\nExisting aliases, regions and numeric bounds are retained for matching variable names.", style="Small.TLabel").pack(anchor="w", pady=8)
        editor = tk.Text(frame, wrap="none", undo=True, padx=10, pady=10, relief="solid", borderwidth=1)
        editor.pack(fill="both", expand=True)
        previous = {f["name"]: copy.deepcopy(f) for f in self.snapshot["schema"]}
        for field in self.snapshot["schema"]:
            choices = ";".join(f"{code}={label}" for code, label in field.get("choices", {}).items())
            editor.insert("end", f'{field["name"]} | {field["label"]} | {field["type"]} | {"yes" if field["required"] else "no"} | {choices}\n')
        error = tk.StringVar()
        ttk.Label(frame, textvariable=error, style="Error.TLabel", wraplength=850).pack(fill="x", pady=5)
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=6)
        def apply():
            try:
                from server import parse_schema
                fields = []
                for line in editor.get("1.0", "end").splitlines():
                    if not line.strip():
                        continue
                    parts = [part.strip() for part in line.split("|")]
                    if len(parts) not in {4, 5}:
                        raise InputError("Each line needs variable | label | type | required | choices.")
                    name, label, kind, required = parts[:4]
                    if required.lower() not in {"yes", "no", "true", "false", "y", "n"}:
                        raise InputError("Required must be yes or no.")
                    field = {**previous.get(name, {}), "name": name, "label": label, "type": kind, "required": required.lower() in {"yes", "true", "y"}}
                    field.pop("profile", None)
                    if kind == "choice":
                        choices = {}
                        for item in (parts[4] if len(parts) == 5 else "").split(";"):
                            code, sep, choice_label = item.partition("=")
                            if not sep or code.strip() in choices:
                                raise InputError("Choices need unique code=label pairs, separated by semicolons.")
                            choices[code.strip()] = choice_label.strip()
                        field["choices"] = choices
                    else:
                        field.pop("choices", None)
                    fields.append(field)
                fields = parse_schema(fields)
            except (InputError, ValueError) as exc:
                error.set(str(exc))
                return
            if self._confirm_schema_change(custom=True):
                dialog.destroy()
                self._with_draft(lambda: self._submit("Applying categories and reprocessing sources", lambda: self.session.set_schema(fields)))
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right")
        ttk.Button(buttons, text="Apply categories", command=apply).pack(side="right", padx=8)

    def import_template(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(parent=self.root, title="Import blank spreadsheet", filetypes=[("Blank spreadsheets", "*.xlsx *.csv"), ("All files", "*")])
        if path:
            self._with_draft(lambda: self._submit("Inspecting blank spreadsheet", lambda: self.session.load_expected_fields(path) if self.snapshot.get("phase") in {"empty", "design"} else self.session.import_template(path)))

    def load_template_sample(self, name):
        self._with_draft(lambda: self._submit("Loading fictional spreadsheet", lambda: self.session.load_sample_template(name)))

    def configure_template(self):
        template = self.snapshot.get("template")
        if self.busy or not template:
            return
        try:
            row = int(self.header_var.get())
        except ValueError:
            messagebox.showerror("Header row", "Use a whole row number.", parent=self.root)
            return
        sheet = self.sheet_var.get()
        def perform():
            revision = self.snapshot["template"]["revision"]
            self._submit("Inspecting selected worksheet", lambda: self.session.configure_template(sheet, row, revision))
        self._with_draft(perform)

    def _xlsx_convertible(self, template=None):
        """A CSV template whose columns are exactly the profile fields can be exported as the same workbook."""
        template = template if template is not None else self.snapshot.get("template") or {}
        return (template.get("format") == "csv" and self.snapshot.get("profile") == "pace-auto-v1"
                and [column["name"] for column in template.get("columns", [])] == [field["name"] for field in self.snapshot["schema"]])

    def _set_export_controls(self, enabled):
        template = self.snapshot.get("template") or {}
        available = {"csv": bool(enabled), "xlsx": bool(enabled and (template.get("format") == "xlsx" or self._xlsx_convertible(template)))}
        for format, button in (("csv", self.export_csv_button), ("xlsx", self.export_xlsx_button)):
            button.state(["!disabled"] if available[format] else ["disabled"])
        for menu, index, format in getattr(self, "export_menu_entries", []):
            menu.entryconfigure(index, state="normal" if available[format] else "disabled")

    def _render_spreadsheet(self):
        schema, template = self.snapshot["schema"], self.snapshot.get("template")
        self.export_help.set("Staging export • source MRN groups assessments; study REDCap mapping pending. Exports include approved records." if self.snapshot.get("profile") == "neurology-training-v1" else "XLSX retains supported blank-template layout. CSV contains values only. Exports include approved records.")
        if any(record.get("bundleSources") for record in self.snapshot["records"]):
            self.export_help.set("One patient review row per confirmed source bundle. " + self.export_help.get())
        if self.snapshot.get("profile") == "pace-auto-v1":
            self.export_help.set("One row per approved patient using the 512 PACE columns. Temporary record_id values identify new rows and are separate from MRN. Choose automatic record numbering for new REDCap records during import. Confirm the column mapping before export.")
        if self.snapshot.get("patientRowExportWarning"):
            self.export_help.set(self.export_help.get() + " " + self.snapshot["patientRowExportWarning"])
        self.source_tree.delete(*self.source_tree.get_children())
        self.mapping_display = {f'{f["label"]} ({f["name"]})': f["name"] for f in schema}
        self.mapping_combo.configure(values=["Unassigned", "Leave blank"] + list(self.mapping_display))
        for field in schema:
            self.source_tree.insert("", "end", iid=field["name"], values=(field["label"], field["name"]))
        self.preview_tree.delete(*self.preview_tree.get_children())
        preview = self.snapshot.get("templatePreview")
        if template:
            self.mapping_label.set(f'{template["name"]}  ·  {template["sheet"] or "CSV"}  ·  header row {template["headerRow"]}')
            self.sheet_combo.configure(values=template.get("sheets", [template["sheet"]]) or [template["sheet"]])
            self.sheet_var.set(template["sheet"] or "CSV")
            self.header_var.set(str(template["headerRow"]))
            self.mapping_state.configure(text="Mapping confirmed" if template["confirmed"] else "Mapping unconfirmed — review each assignment")
            self._render_template_preview()
            remaining = sum(column["name"] not in self.mappings for column in template["columns"])
            self.blank_remaining_button.configure(text=f"Leave remaining {remaining} columns blank…")
            self.mapping_errors.set("\n".join(list(template.get("warnings", [])) + preview["errors"] + self.snapshot.get("schemaWarnings", [])))
        else:
            self.mapping_label.set("Choose a blank spreadsheet or create columns from your categories")
            self.mapping_errors.set("Every destination requires a category or explicit Leave blank. The record identifier must be mapped exactly once.")
            self.sheet_var.set("")
            self.mapping_state.configure(text="No mapping yet")
            self.preview_range.set("No destination columns")
            self.blank_remaining_button.configure(text="Leave remaining columns blank…")
        if template and template.get("format") == "csv":
            self.export_help.set(self.export_help.get() + " For XLSX export, import an XLSX template or use categories as columns.")
        self._refresh_destinations()
        enabled = bool(preview and preview["ready"] and not self.editor_dirty and not self.busy)
        self._set_export_controls(enabled)
        self.root.after_idle(self._size_spreadsheet_upper)

    def move_preview_columns(self, direction):
        template = self.snapshot.get("template")
        if template:
            maximum = ((len(template["columns"]) - 1) // 12) * 12
            self.preview_offset = max(0, min(maximum, self.preview_offset + direction * 12))
            self._render_template_preview()

    def _render_template_preview(self):
        template = self.snapshot.get("template")
        preview = self.snapshot.get("templatePreview") or {}
        if not template:
            return
        previous = self.preview_tree.selection()
        self.preview_tree.delete(*self.preview_tree.get_children())
        all_columns = [column["name"] for column in template["columns"]]
        self.preview_offset = max(0, min(self.preview_offset, ((len(all_columns) - 1) // 12) * 12))
        columns = all_columns[self.preview_offset:self.preview_offset + 12]
        self.preview_range.set(f"Columns {self.preview_offset + 1} through {self.preview_offset + len(columns)} of {len(all_columns)}. Export includes every column.")
        keys = ["status"] + [f"c{index}" for index in range(len(columns))]
        self.preview_tree.configure(columns=keys)
        for key, title in zip(keys, ["Review status"] + columns):
            self.preview_tree.heading(key, text=title)
            self.preview_tree.column(key, width=145, minwidth=90, stretch=False)
        for row in preview.get("rows", []):
            self.preview_tree.insert("", "end", iid=row["id"], values=(["Approved" if row["status"] == "approved" else "Draft"] + [row["values"].get(col, "") for col in columns]))
        selected = previous[0] if previous else self.selected_record
        if selected and self.preview_tree.exists(selected):
            self.preview_tree.selection_set(selected)

    def _refresh_destinations(self):
        selected = self.destination_tree.selection()
        self.destination_tree.delete(*self.destination_tree.get_children())
        template = self.snapshot.get("template")
        if not template:
            return
        preview = self.snapshot.get("templatePreview") or {}
        selection = self.preview_tree.selection()
        example = next((r for r in preview.get("rows", []) if selection and r["id"] == selection[0]), None)
        if example is None:
            example = next(iter(preview.get("rows", [])), None)
        source_record = next((r for r in self.snapshot["records"] if example and r["id"] == example["id"]), None)
        self.example_record = source_record
        labels = {f["name"]: f["label"] for f in self.snapshot["schema"]}
        query = self.destination_query.get().strip().casefold()
        status_filter = self.destination_filter.get()
        for index, column in enumerate(template["columns"]):
            name = column["name"]
            value = self.mappings.get(name)
            label = "Unassigned" if name not in self.mappings else "Leave blank" if value is None else labels.get(value, value)
            if query and query not in (name + " " + label).casefold():
                continue
            if status_filter == "Unassigned" and name in self.mappings:
                continue
            if status_filter == "Assigned" and (name not in self.mappings or value is None):
                continue
            if status_filter == "Leave blank" and (name not in self.mappings or value is not None):
                continue
            sample = source_record["values"].get(value, "") if source_record else ""
            self.destination_tree.insert("", "end", iid=f"dest{index}", values=(name, label, sample))
        if selected and self.destination_tree.exists(selected[0]):
            self.destination_tree.selection_set(selected[0])
        elif self.destination_tree.get_children():
            self.destination_tree.selection_set(self.destination_tree.get_children()[0])
        self._destination_selected()

    def _destination_selected(self, _event=None):
        selection = self.destination_tree.selection()
        if not selection:
            return
        column = self.destination_tree.item(selection[0], "values")[0]
        value = self.mappings.get(column)
        self.mapping_column.set(column)
        display = "Unassigned" if column not in self.mappings else "Leave blank" if value is None else next((label for label, name in self.mapping_display.items() if name == value), "Unassigned")
        self.mapping_choice.set(display)
        example = getattr(self, "example_record", None)
        self.example_value.set("Example: " + (example["values"].get(value, "") if example else "No document loaded"))

    def assign_column(self, _event=None, *, column=None, source=None):
        if self.busy or not self.snapshot.get("template"):
            return
        selection = self.destination_tree.selection()
        if column is None:
            if not selection:
                return
            column = self.destination_tree.item(selection[0], "values")[0]
            choice = self.mapping_choice.get()
            source = None if choice == "Leave blank" else self.mapping_display.get(choice)
            if choice == "Unassigned":
                mappings = dict(self.mappings)
                mappings.pop(column, None)
            else:
                mappings = {**self.mappings, column: source}
        else:
            mappings = {**self.mappings, column: source}
        self._save_mapping(mappings, False, "Saving column assignment")

    def suggest_mapping(self):
        template = self.snapshot.get("template")
        if self.busy or not template:
            return
        # Suggestions remain a draft and must still be deliberately confirmed.
        mappings = dict(template.get("suggestions", {}))
        self._save_mapping(mappings, False, "Saving suggested assignments as draft")

    def confirm_mapping(self):
        template = self.snapshot.get("template")
        if self.busy or not template:
            return
        self._save_mapping(dict(self.mappings), True, "Confirming column mapping")

    def leave_remaining_columns_blank(self):
        template = self.snapshot.get("template")
        if self.busy or not template:
            return
        count = sum(column["name"] not in self.mappings for column in template["columns"])
        if not count:
            self.status.set("Every destination already has an assignment. Review and confirm the mapping.")
            return
        if not messagebox.askyesno("Leave remaining columns blank", f"Explicitly leave the remaining {count} unassigned destination columns blank? Existing assignments stay in place. You must still confirm the complete column mapping before export.", parent=self.root):
            return
        def perform():
            revision = self.snapshot["template"]["revision"]
            self._submit("Leaving unassigned columns blank", lambda: self.session.leave_remaining_columns_blank(revision))
        self._with_draft(perform)

    def _save_mapping(self, mappings, confirmed, title):
        def perform():
            revision = self.snapshot["template"]["revision"]
            self._submit(title, lambda: self.session.set_mapping(mappings, confirmed, revision))
        self._with_draft(perform)

    def _drag_start(self, event):
        self.drag_field = self.source_tree.identify_row(event.y)

    def _drag_drop(self, event):
        if not self.drag_field or self.busy:
            return
        x, y = event.x_root - self.destination_tree.winfo_rootx(), event.y_root - self.destination_tree.winfo_rooty()
        target = self.destination_tree.identify_row(y)
        if 0 <= x < self.destination_tree.winfo_width() and target:
            column = self.destination_tree.item(target, "values")[0]
            self.assign_column(column=column, source=self.drag_field)
        self.drag_field = None

    def export(self, format):
        if self.busy:
            return
        if self.editor_dirty:
            self._with_draft(lambda: self.export(format))
            return
        template = self.snapshot.get("template")
        if not template:
            return
        convert = format == "xlsx" and template.get("format") != "xlsx"
        if convert and not self._xlsx_convertible(template):
            self.status.set("XLSX export needs an XLSX template. Import one or use categories as columns.")
            return
        if not (self.snapshot.get("templatePreview") or {}).get("ready"):
            self.status.set("Approve the applicable fields and confirm the column mapping before export.")
            return
        path = filedialog.asksaveasfilename(parent=self.root, title=f"Export approved records as {format.upper()}", defaultextension="." + format, initialfile="reviewed-records." + format, filetypes=[(format.upper(), "*." + format)])
        if path:
            # The domain checks captured revision and approval gates after Save As.
            revision = template["revision"]
            def run():
                if not convert:
                    return self.session.export(format, path, revision)
                # Same 512 columns as an Excel workbook: carry the confirmed mapping across unchanged.
                if self.session.snapshot()["template"]["revision"] != revision:
                    raise InputError("The column mapping changed. Review it and export again.")
                mappings, confirmed = dict(template["mappings"]), bool(template.get("confirmed"))
                self.session.use_categories_as_columns()
                self.session.set_mapping(mappings, confirmed)
                return self.session.export(format, path, self.session.snapshot()["template"]["revision"])
            self._submit("Exporting approved records", run, lambda _: self.status.set("Approved records exported successfully."))

    def save_project(self, save_as=False, callback=None):
        if self.busy:
            return
        def perform():
            path = None if save_as else self.snapshot.get("projectPath")
            if not path:
                path = filedialog.asksaveasfilename(parent=self.root, title=f"Save {PRODUCT_NAME} project", defaultextension=".json", initialfile="qwikcap-project.json", filetypes=[(f"{PRODUCT_NAME} project", "*.json")])
            if not path:
                return
            self._submit("Saving local project", lambda: self.session.save_project(path), lambda _: callback() if callback else self.status.set("Project saved. Reopening requires fresh field confirmation and approval."))
        self._with_draft(perform)

    def _guard_unsaved(self, action):
        if self.busy:
            return
        if self._draft_unsent:
            self._persist_design(lambda: self._guard_unsaved(action))
            return
        if self.snapshot["dirty"] or self.editor_dirty:
            answer = messagebox.askyesnocancel("Save changes?", "Save your changes before continuing?\n\nYes: Save · No: Discard · Cancel: Keep working", parent=self.root)
            if answer is None:
                return
            if answer:
                self.save_project(callback=action)
                return
        action()

    def open_project(self):
        if self.busy:
            return
        if self._camera_active():
            messagebox.showinfo(
                "Camera capture is open",
                "Close camera capture and wait until its patients have been read before starting or opening another project.",
                parent=self.root,
            )
            return
        path = filedialog.askopenfilename(parent=self.root, title=f"Open {PRODUCT_NAME} project", filetypes=[(f"{PRODUCT_NAME} project", "*.json"), ("All files", "*")])
        if path:
            self._guard_unsaved(lambda: self._submit("Opening and reprocessing project", lambda: self.session.open_project(path), lambda _: self.status.set("Project opened. All confirmations and approvals require fresh review.")))

    def new_project(self):
        if self._camera_active():
            messagebox.showinfo(
                "Camera capture is open",
                "Close camera capture and wait until its patients have been read before starting or opening another project.",
                parent=self.root,
            )
            return
        settings = getattr(self, "settings_dir", None)
        saved = redcap_setup.saved(settings) if settings else None
        def reset_project():
            self.session.reset()
            if saved:
                try:
                    return self.session.setup_redcap_project(saved[0], saved[1])
                except InputError:
                    pass
            return self.session.use_pace_auto_profile()
        self._guard_unsaved(lambda: self._submit("Starting new project", reset_project))

    def start_first_run(self):
        """On launch: reuse the saved REDCap files, or ask for them the first time."""
        saved = redcap_setup.saved(self.settings_dir) if self.settings_dir else None
        if not saved:
            self.show_redcap_setup(first_run=True)
            return
        template, dictionary, info = saved
        def apply():
            try:
                return self.session.setup_redcap_project(template, dictionary)
            except InputError as exc:
                return {"error": str(exc)}
        def done(result):
            if result.get("error"):
                self.show_redcap_setup(first_run=True, error="Your saved REDCap files could not be used: " + result["error"])
            else:
                self.status.set(f"REDCap project: {info.get('templateName', 'import template')} · {result['columns']} columns.")
                self.root.after(150, self.show_welcome)
        self._submit("Loading your REDCap project", apply, done)

    def show_welcome(self, force=False):
        """Offer the guided walkthrough on launch, unless the user ticked "Don't show this again"."""
        if not force and not walkthrough.show_welcome(getattr(self, "settings_dir", None)):
            return
        if getattr(self, "welcome_dialog", None) is not None and self.welcome_dialog.winfo_exists():
            return
        dialog = self.welcome_dialog = tk.Toplevel(self.root)
        dialog.title(f"Welcome to {PRODUCT_NAME}")
        dialog.configure(background=BG)
        dialog.transient(self.root)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=(26, 22, 26, 18))
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"Welcome to {PRODUCT_NAME}", style="Title.TLabel").pack(anchor="w")
        ttk.Label(body, text="QwikCap reads your scanned forms and fills in the REDCap answers for you. You check the highlighted "
                             "ones, approve each patient, and export a file ready for REDCap's Data Import Tool.\n\n"
                             "Would you like a quick tour? It points at each step in turn and takes about a minute.",
                  wraplength=440, justify="left").pack(anchor="w", pady=(8, 14))
        hide = tk.BooleanVar(value=False)
        ttk.Checkbutton(body, text="Don't show this again", variable=hide).pack(anchor="w")
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(16, 0))
        def close(tour):
            if getattr(self, "settings_dir", None):
                walkthrough.set_hide_welcome(self.settings_dir, hide.get())
            self.welcome_dialog = None
            dialog.destroy()
            if tour:
                self.root.after(100, self.start_tour)
        ttk.Button(buttons, text="Not now", command=lambda: close(False)).pack(side="left")
        ttk.Button(buttons, text="Take the guided tour", style="Accent.TButton", command=lambda: close(True)).pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", lambda: close(False))
        dialog.bind("<Escape>", lambda _event: close(False))
        dialog.update_idletasks()
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - dialog.winfo_reqwidth()) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - dialog.winfo_reqheight()) // 3)
        dialog.geometry(f"+{x}+{y}")
        self.welcome_parts = (hide, close)

    def start_tour(self):
        if getattr(self, "tour", None) is not None and self.tour.bubble is not None:
            return
        self.tour = walkthrough.Tour(self, on_finish=lambda: setattr(self, "tour", None)).start()

    def show_redcap_setup(self, first_run=False, error=""):
        """Ask for the study's REDCap Data Import Template and Data Dictionary, then configure the project from them."""
        if self.redcap_dialog is not None and self.redcap_dialog.winfo_exists():
            self.redcap_dialog.lift()
            return
        if self.session.snapshot().get("records"):
            messagebox.showinfo("Set up REDCap project", "Save this project and choose File > New project before changing the REDCap setup.", parent=self.root)
            return
        dialog = self.redcap_dialog = tk.Toplevel(self.root)
        dialog.title("Set up your REDCap project")
        dialog.configure(background=BG)
        dialog.transient(self.root)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=(26, 22, 26, 20))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        chosen = {"template": tk.StringVar(), "dictionary": tk.StringVar()}
        shown = {"template": tk.StringVar(), "dictionary": tk.StringVar()}
        message = tk.StringVar(value=error)

        def close():
            self.redcap_dialog = None
            dialog.grab_release()
            dialog.destroy()
            if first_run:
                self.root.after(150, self.show_welcome)

        def ask():
            for child in body.winfo_children():
                child.destroy()
            ttk.Label(body, text="Set up your REDCap project", style="Title.TLabel").grid(row=0, column=0, columnspan=2, sticky="w")
            ttk.Label(body, text="QwikCap fills your project's REDCap import file. Download these two files from your project in REDCap, "
                                 "then choose them here. You only do this once.", style="Small.TLabel", wraplength=520,
                      justify="left").grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 18))
            steps = (("template", "1   Data Import Template", "In REDCap: Applications › Data Import Tool › Download your Data Import Template (.csv)",
                      [("REDCap import template", "*.csv *.xlsx")], redcap_setup.check_template_type),
                     ("dictionary", "2   Codebook", "In REDCap: Codebook › Print page › Save as PDF (.pdf). "
                      "The Data Dictionary (.csv) from Project Setup also works.",
                      [("REDCap codebook or data dictionary", "*.pdf *.csv")], redcap_setup.check_specification_type))
            for index, (key, title, where, types, check) in enumerate(steps):
                row = 2 + index * 3
                ttk.Label(body, text=title, style="Heading.TLabel").grid(row=row, column=0, sticky="w")
                ttk.Label(body, text=where, style="Small.TLabel", wraplength=400,
                          justify="left").grid(row=row + 1, column=0, sticky="w")
                ttk.Label(body, textvariable=shown[key], style="Summary.TLabel").grid(row=row + 2, column=0, sticky="w", pady=(2, 14))
                def choose(key=key, title=title, types=types, check=check):
                    path = filedialog.askopenfilename(parent=dialog, title="Choose the " + title.split("   ")[1], filetypes=types)
                    if not path:
                        return
                    try:
                        check(path)
                    except redcap_setup.SetupError as exc:
                        message.set(str(exc))
                        return
                    chosen[key].set(path)
                    message.set("")
                    refresh()
                ttk.Button(body, text="Choose…", command=choose).grid(row=row, column=1, rowspan=2, sticky="e", padx=(16, 0))
            ttk.Label(body, textvariable=message, style="Error.TLabel", wraplength=520, justify="left").grid(row=8, column=0, columnspan=2, sticky="w")
            buttons = ttk.Frame(body)
            buttons.grid(row=9, column=0, columnspan=2, sticky="ew", pady=(14, 0))
            buttons.columnconfigure(0, weight=1)
            if first_run:
                ttk.Button(buttons, text="Use the built-in PACE setup", command=close).grid(row=0, column=0, sticky="w")
            else:
                ttk.Button(buttons, text="Cancel", command=close).grid(row=0, column=0, sticky="w")
            setup_button = ttk.Button(buttons, text="Set up project", style="Accent.TButton", command=configure)
            setup_button.grid(row=0, column=1, sticky="e")
            def refresh():
                for key, var in chosen.items():
                    shown[key].set("✓  " + Path(var.get()).name if var.get() else "No file chosen")
                ready = all(var.get() and Path(var.get()).is_file() for var in chosen.values())
                setup_button.state(["!disabled"] if ready else ["disabled"])
            dialog.redcap_refresh = refresh
            refresh()

        def configure():
            if self._camera_active():
                message.set("Close camera capture and wait until its patients have been read before starting or opening another project.")
                return
            template, dictionary = chosen["template"].get(), chosen["dictionary"].get()
            def apply():
                try:
                    return self.session.setup_redcap_project(template, dictionary)
                except InputError as exc:
                    return {"error": str(exc)}
            def done(result):
                if not dialog.winfo_exists():
                    return
                if result.get("error"):
                    message.set(result["error"])
                    return
                if self.settings_dir:
                    try:
                        redcap_setup.save(template, dictionary, self.settings_dir)
                    except OSError as exc:
                        result["warnings"] = result["warnings"] + [f"The files could not be saved for next time: {exc}"]
                summary(result)
                self.status.set(f"REDCap project ready: {result['columns']} columns from {result['templateName']}.")
            self._submit("Setting up your REDCap project", apply, done)

        def summary(result):
            for child in body.winfo_children():
                child.destroy()
            ttk.Label(body, text="Your project is ready", style="Title.TLabel").grid(row=0, column=0, sticky="w")
            forms = result["forms"]
            ttk.Label(body, text=f"{result['columns']} import columns · {len(forms)} form{'s' if len(forms) != 1 else ''} · {result['fields']} answers to review per patient",
                      style="Summary.TLabel").grid(row=1, column=0, sticky="w", pady=(6, 10))
            reader = ("These are the PACE forms. QwikCap reads them automatically, including tick boxes and circled answers."
                      if result["reader"] == "pace" else
                      "QwikCap looks for each question's label on your scanned forms. Answers it cannot find are highlighted "
                      "so you can type them or draw where they are.")
            ttk.Label(body, text=reader, wraplength=520, justify="left").grid(row=2, column=0, sticky="w", pady=(0, 10))
            frame, tree = self._tree(body, ("form", "columns"), ("FORM", "COLUMNS"), (400, 100), height=min(9, max(3, len(forms))))
            tree.column("columns", anchor="e", stretch=False)
            for form in forms:
                tree.insert("", "end", values=(redcap_setup.form_title(form["name"]), form["columns"]))
            frame.grid(row=3, column=0, sticky="ew")
            notes = list(result["warnings"])
            if result["bookkeeping"]:
                notes.insert(0, f"{len(result['bookkeeping'])} REDCap bookkeeping columns (repeat instrument, form status…) are left blank for REDCap to fill.")
            if notes:
                ttk.Label(body, text="\n".join("• " + note for note in notes), style="Small.TLabel", wraplength=520,
                          justify="left").grid(row=4, column=0, sticky="w", pady=(10, 0))
            ttk.Button(body, text="Start reviewing", style="Accent.TButton", command=close).grid(row=5, column=0, sticky="e", pady=(16, 0))

        dialog.protocol("WM_DELETE_WINDOW", close)
        ask()
        dialog.update_idletasks()
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - dialog.winfo_reqwidth()) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - dialog.winfo_reqheight()) // 3)
        dialog.geometry(f"+{x}+{y}")
        try:
            dialog.grab_set()
        except tk.TclError:
            pass
        self.redcap_dialog_parts = (chosen, message, configure)

    def cancel_processing(self):
        if self.busy:
            self.status.set("Cancelling local processing…")
            # stop_jobs can wait for process termination; keep it off Tk's thread.
            threading.Thread(target=self.session.cancel, name="FormbridgeCancel", daemon=True).start()

    def request_close(self):
        if self.closing:
            return
        if self.busy:
            if messagebox.askyesno("Stop processing and close?", "Stop current processing, then review whether to save changes before closing?", parent=self.root):
                self._after_busy = self.request_close
                self.cancel_processing()
            return
        self._guard_unsaved(self._start_close)

    def _start_close(self):
        self.closing = True
        self.status.set("Closing local workspace…")
        self.session.begin_operation()
        self.busy = True
        self._operation_id += 1
        self._set_busy(True)
        self.commands.put((self._operation_id, self.session.close))

    def _finish_close(self):
        self._discard_capture_queue()
        if getattr(self, "capture_window", None) is not None:
            self.capture_window.close()
        self.commands.put(None)
        self.photo = None
        self.root.destroy()


def verify_startup(output):
    """Verify a new empty window without loading documents or showing dialogs."""
    report = {"format": "quickcap-startup-verification-v1", "status": "failed",
              "frozen": bool(getattr(sys, "frozen", False)), "checks": []}
    root = app = None
    stage = "create-window"
    def checked(condition):
        if not condition:
            raise RuntimeError("Native startup verification failed")
    try:
        root = tk.Tk()
        app = DesktopApp(root)
        failures = []
        def check_window():
            nonlocal stage
            try:
                stage = "mapped-pace-window"
                root.update_idletasks()
                checked(root.winfo_exists() and root.winfo_viewable())
                checked(PRODUCT_NAME in root.title())
                state = app.session.snapshot()
                checked(state["records"] == [] and len(state["schema"]) == 512 and state["profile"] == "pace-auto-v1")
                checked(not state["dirty"] and not state["projectPath"])
                checked(app.notebook.winfo_ismapped() and not app.cancel_button.winfo_ismapped())
                checked(len(app.notebook.tabs()) == 2 and app.thread.is_alive())
                report["checks"].append(stage)
                stage = "bundled-pace-catalog"
                state = app.session.snapshot()
                checked(len(state["expectedFields"]) == len(state["template"]["columns"]) == 512)
                fields = {field["name"]: field for field in state["expectedFields"]}
                label = "Taken, no change in symptoms"
                checked(fields["med_caf"]["choices"]["2"] == label)
                checked(fields["med_caf_v2"]["choices"]["3"] == label)
                checked(state["records"] == [] and len(state["schema"]) == 512)
                app._render(state)
                app.show_study_fields()
                root.update_idletasks()
                checked(app.catalog_window.winfo_viewable())
                checked(len(app.catalog_tree.get_children()) == 512)
                checked(app.catalog_tree.exists("med_caf") and app.catalog_tree.exists("med_caf_v2"))
                report["checks"].append(stage)
                report.update(status="passed", catalogFields=512, records=0, activeFields=512,
                              title=root.title(), windowSystem=root.tk.call("tk", "windowingsystem"),
                              tkVersion=str(root.tk.call("info", "patchlevel")))
            except Exception:
                failures.append(stage)
            finally:
                root.quit()
        root.after(150, check_window)
        root.mainloop()
        if failures:
            report.update(status="failed", failedCheck=failures[0])
    except Exception:
        report.update(status="failed", failedCheck=stage)
    finally:
        if app is not None:
            app.commands.put(None)
            app.thread.join(timeout=5)
            app.session.close()
            if app.thread.is_alive():
                report.update(status="failed", failedCheck="domain-thread-cleanup")
        if root is not None:
            root.destroy()
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0 if report["status"] == "passed" else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-startup", type=Path, metavar="REPORT.json",
                        help="Verify a new empty native window, write a report and exit")
    args = parser.parse_args(argv)
    if args.verify_startup is not None:
        return verify_startup(args.verify_startup)
    root = tk.Tk()
    app = DesktopApp(root)
    # Only the real app logs approvals; tests and verification runs never touch the lab log.
    app.session.review_log_path = review_log.log_path()
    app.settings_dir = redcap_setup.settings_dir()
    threading.Thread(target=local_model.start, daemon=True).start()   # optional second reader for handwriting
    threading.Thread(target=pipeline.warm_vision_reader, daemon=True).start()   # so the first page is not slow
    root.after(300, app.start_first_run)
    root.mainloop()
    local_model.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
