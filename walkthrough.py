"""Guided walkthrough: a callout with a pointed arrow on each control, one step at a time.

Each step names the widgets it can point at, in order of preference. The first
one that is on screen gets a blue ring and the arrow; when none is (an empty
project hides the answer panel), the callout points at the panel the control
will appear in, or sits in the middle of the window without an arrow.
"""
from __future__ import annotations

import json
from pathlib import Path
import tkinter as tk
from tkinter import ttk

PREFERENCES = "preferences.json"
BUBBLE_WIDTH = 330
ARROW = 14
GAP = 6
RING = 3
# Set by style(); the app passes its palette so this module never imports desktop.
COLORS = {"background": "#f5f6f8", "surface": "#ffffff", "accent": "#2f6fed"}


def preferences_path(settings_dir):
    return Path(settings_dir).parent / PREFERENCES if settings_dir else None


def show_welcome(settings_dir):
    path = preferences_path(settings_dir)
    if path is None:
        return False
    try:
        return not json.loads(path.read_text()).get("hideWelcome", False)
    except (OSError, ValueError):
        return True


def set_hide_welcome(settings_dir, hide):
    path = preferences_path(settings_dir)
    if path is None:
        return
    try:
        current = json.loads(path.read_text())
    except (OSError, ValueError):
        current = {}
    current["hideWelcome"] = bool(hide)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(current, indent=2))


def steps(app):
    """(title, text, [widget names to point at, best first], tab index or None)."""
    return [
        ("Add a patient's forms",
         "Start here. Choose one patient's scanned PDFs, or a small batch of patients. QwikCap groups the pages by MRN "
         "and asks you to check each patient's name and birth date against the sticker.",
         ["add_documents_button"], 0),
        ("Your patients",
         "Each patient you add appears here with how many answers you've confirmed. Click a patient to review them.",
         ["queue_tree", "review_left"], 0),
        ("The original page",
         "The scanned page sits in the middle so you can compare it with each answer. Use the arrows to turn pages and "
         "− / ＋ to zoom. Double-click the page to zoom in.",
         ["source_tools", "review_center"], 0),
        ("Answers filled in for you",
         "Every REDCap answer QwikCap read is listed here. Rows in amber need a look: blank, unreadable or read from a scan. "
         "Unhighlighted rows matched a box on the form.",
         ["review_field_frame", "review_right"], 0),
        ("Confirm the clean matches at once",
         "One click confirms every unhighlighted answer. The list then shows only what is left to check.",
         ["confirm_matched_button", "review_right"], 0),
        ("Fix and confirm the rest",
         "Select a highlighted answer, compare it with the page, type a correction if needed, then click Confirm & next. "
         "Right-click an answer to redraw where it was read from.",
         ["confirm_next_button", "review_right"], 0),
        ("Approve the patient",
         "When every answer is confirmed, enter your name and approve. Approval is what lets the patient's row be exported.",
         ["approve_button", "reviewer_entry", "review_right"], 0),
        ("Export for REDCap",
         "Open Export to check the preview and save the file in your project's import template, ready for REDCap's Data Import Tool.",
         ["export_tab_anchor"], 1),
    ]


class Tour:
    def __init__(self, app, on_finish=None):
        self.app, self.root, self.on_finish = app, app.root, on_finish
        self.items = steps(app)
        self.index = 0
        self.bubble = self.ring = None
        self._placing = False
        self.previous_tab = app.notebook.index("current")
        # Follow the window if it moves or resizes; the handler does nothing once the tour ends.
        self.root.bind("<Configure>", lambda event: self._place() if event.widget is self.root else None, add="+")

    # Widgets -----------------------------------------------------------------
    def _target(self, names):
        for name in names:
            if name == "export_tab_anchor":
                return self.app.notebook, self._tab_box(1)
            widget = getattr(self.app, name, None)
            try:
                if widget is not None and widget.winfo_ismapped() and widget.winfo_width() > 4:
                    return widget, None
            except tk.TclError:
                continue
        return None, None

    def _tab_box(self, index):
        notebook = self.app.notebook
        try:
            x, y, width, height = notebook.bbox(index)
        except (tk.TclError, ValueError):
            return None
        return notebook.winfo_rootx() + x, notebook.winfo_rooty() + y, width, height

    # Drawing -----------------------------------------------------------------
    def start(self):
        self.show(0)
        return self

    def show(self, index):
        self.index = max(0, min(index, len(self.items) - 1))
        tab = self.items[self.index][3]
        if tab is not None and tab != 1:
            self.app.notebook.select(tab)
        self.root.update_idletasks()
        self._draw()

    def _clear(self):
        for window in (self.bubble, self.ring):
            if window is not None:
                try:
                    window.destroy()
                except tk.TclError:
                    pass
        self.bubble = self.ring = None

    def _draw(self):
        self._clear()
        title, text, _names, _tab = self.items[self.index]
        bubble = self.bubble = tk.Toplevel(self.root)
        bubble.overrideredirect(True)
        bubble.attributes("-topmost", True)
        bubble.configure(background=COLORS["background"])
        canvas = self.canvas = tk.Canvas(bubble, highlightthickness=0, background=COLORS["background"])
        canvas.pack(fill="both", expand=True)
        card = ttk.Frame(canvas, padding=(16, 14, 16, 12), style="Tour.TFrame")
        ttk.Label(card, text=f"Step {self.index + 1} of {len(self.items)}", style="TourStep.TLabel").pack(anchor="w")
        ttk.Label(card, text=title, style="TourTitle.TLabel", wraplength=BUBBLE_WIDTH - 48, justify="left").pack(anchor="w", pady=(2, 6))
        ttk.Label(card, text=text, style="TourText.TLabel", wraplength=BUBBLE_WIDTH - 48, justify="left").pack(anchor="w")
        buttons = ttk.Frame(card, style="Tour.TFrame")
        buttons.pack(fill="x", pady=(12, 0))
        ttk.Button(buttons, text="Skip tour", style="Compact.TButton", command=self.finish).pack(side="left")
        last = self.index == len(self.items) - 1
        ttk.Button(buttons, text="Done" if last else "Next ›", style="Accent.TButton",
                   command=self.finish if last else lambda: self.show(self.index + 1)).pack(side="right")
        if self.index:
            ttk.Button(buttons, text="‹ Back", style="Compact.TButton", command=lambda: self.show(self.index - 1)).pack(side="right", padx=(0, 6))
        self.card = card
        self.card_window = canvas.create_window(0, 0, window=card, anchor="nw")
        for key, action in (("<Right>", lambda _e: self.show(self.index + 1)), ("<Return>", lambda _e: self.finish() if last else self.show(self.index + 1)),
                            ("<Left>", lambda _e: self.show(self.index - 1)), ("<Escape>", lambda _e: self.finish())):
            bubble.bind(key, action)
        # Windows puts an override-redirect window at the screen's corner when it first maps it,
        # whatever geometry was set before. Map it first, then position it, then let it settle.
        bubble.update_idletasks()
        self._place()
        if bubble.state() != "withdrawn":
            bubble.update_idletasks()
            bubble.focus_force()

    def _place(self):
        if self.bubble is None or self._placing:
            return
        self._placing = True
        try:
            try:
                self.root.update_idletasks()
                viewable = self.root.winfo_viewable()
            except tk.TclError:
                return
            if not viewable:
                self.bubble.withdraw()
                self._ring(None)
                return
            if self.bubble.state() == "withdrawn":
                self.bubble.deiconify()
            _title, _text, names, tab = self.items[self.index]
            widget, box = self._target(names)
            if widget is not None and box is None:
                box = (widget.winfo_rootx(), widget.winfo_rooty(), widget.winfo_width(), widget.winfo_height())
            self.card.update_idletasks()
            width, height = BUBBLE_WIDTH, self.card.winfo_reqheight()
            root_x, root_y, root_w, root_h = self.root.winfo_rootx(), self.root.winfo_rooty(), self.root.winfo_width(), self.root.winfo_height()
            canvas = self.canvas
            canvas.delete("shape")
            if box is None:
                side = None
                x, y = root_x + (root_w - width) // 2, root_y + (root_h - height) // 3
                total_w, total_h, offset = width, height, (0, 0)
            else:
                bx, by, bw, bh = box
                room = {"below": root_y + root_h - (by + bh), "above": by - root_y,
                        "left": bx - root_x, "right": root_x + root_w - (bx + bw)}
                if room["below"] >= height + ARROW + GAP + 10:
                    side = "below"
                elif room["above"] >= height + ARROW + GAP + 10:
                    side = "above"
                elif room["left"] >= width + ARROW + GAP + 10:
                    side = "left"
                else:
                    side = "right"
                centre_x, centre_y = bx + bw / 2, by + bh / 2
                if side in ("below", "above"):
                    total_w, total_h = width, height + ARROW
                    x = int(min(max(centre_x - width / 2, root_x + 8), root_x + root_w - width - 8))
                    y = by + bh + GAP if side == "below" else by - GAP - total_h
                    offset = (0, ARROW if side == "below" else 0)
                else:
                    total_w, total_h = width + ARROW, height
                    y = int(min(max(centre_y - height / 2, root_y + 8), root_y + root_h - height - 8))
                    x = bx - GAP - total_w if side == "left" else bx + bw + GAP
                    offset = (ARROW if side == "right" else 0, 0)
            canvas.configure(width=total_w, height=total_h)
            ox, oy = offset
            fill, edge = COLORS["surface"], COLORS["accent"]
            canvas.create_rectangle(ox + 1, oy + 1, ox + width - 1, oy + height - 1, fill=fill, outline=edge, width=2, tags="shape")
            if side is not None:
                # The pointer: a filled triangle from the bubble's edge to the target.
                if side == "below":
                    tip = min(max(centre_x - x, 20), width - 20)
                    points = (tip - ARROW, ARROW + 2, tip, 0, tip + ARROW, ARROW + 2)
                elif side == "above":
                    tip = min(max(centre_x - x, 20), width - 20)
                    points = (tip - ARROW, height - 2, tip, height + ARROW, tip + ARROW, height - 2)
                elif side == "left":
                    tip = min(max(centre_y - y, 20), height - 20)
                    points = (width - 2, tip - ARROW, width + ARROW, tip, width - 2, tip + ARROW)
                else:
                    tip = min(max(centre_y - y, 20), height - 20)
                    points = (ARROW + 2, tip - ARROW, 0, tip, ARROW + 2, tip + ARROW)
                canvas.create_polygon(*points, fill=edge, outline=edge, tags="shape")
            canvas.coords(self.card_window, ox + 2, oy + 2)
            canvas.itemconfigure(self.card_window, width=width - 4, height=height - 4)
            canvas.tag_raise(self.card_window)
            self.bubble.geometry(f"{total_w}x{total_h}+{int(x)}+{int(y)}")
            # Windows keeps an override-redirect window at the screen's corner until it is
            # deiconified after the geometry is set; this is what makes the position take.
            self.bubble.deiconify()
            self.bubble.update_idletasks()
            self._ring(box)
            self.side = side
        finally:
            self._placing = False

    def _ring(self, box):
        if self.ring is not None:
            self.ring.destroy()
            self.ring = None
        if box is None:
            return
        bx, by, bw, bh = box
        ring = self.ring = tk.Toplevel(self.root)
        ring.overrideredirect(True)
        ring.attributes("-topmost", True)
        accent = COLORS["accent"]
        width, height = int(bw) + 2 * (RING + 2), int(bh) + 2 * (RING + 2)
        ring.geometry(f"{width}x{height}+{int(bx) - RING - 2}+{int(by) - RING - 2}")
        try:
            # Where the platform allows it, only the ring is drawn and the control shows through.
            ring.attributes("-transparent", True)
            ring.configure(background="systemTransparent")
            canvas = tk.Canvas(ring, highlightthickness=0, background="systemTransparent")
        except tk.TclError:
            try:
                ring.attributes("-transparentcolor", "#fe00fe")
                ring.configure(background="#fe00fe")
                canvas = tk.Canvas(ring, highlightthickness=0, background="#fe00fe")
            except tk.TclError:
                ring.destroy()
                self.ring = None
                return
        canvas.pack(fill="both", expand=True)
        canvas.create_rectangle(RING, RING, width - RING, height - RING, outline=accent, width=RING)
        ring.lift()
        if self.bubble is not None:
            self.bubble.lift()

    def finish(self):
        self._clear()
        if self.items[self.index][3] == 1 or self.index == len(self.items) - 1:
            self.app.notebook.select(self.previous_tab)
        if self.on_finish:
            self.on_finish()


def style(style_object, font, colors, background=None):
    surface, text, muted, accent = colors
    COLORS.update(surface=surface, accent=accent, background=background or surface)
    style_object.configure("Tour.TFrame", background=surface)
    style_object.configure("TourStep.TLabel", background=surface, foreground=accent, font=(font, 10, "bold"))
    style_object.configure("TourTitle.TLabel", background=surface, foreground=text, font=(font, 14, "bold"))
    style_object.configure("TourText.TLabel", background=surface, foreground=text, font=(font, 12))
