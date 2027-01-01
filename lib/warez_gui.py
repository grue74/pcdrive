# SPDX-License-Identifier: GPL-2.0-or-later
"""The games window of HDD Copy: the list of the IDE64 Warez site, to pick the
games that go to the disk. ide64warez.py downloads and unpacks them."""

import os
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import ide64warez


class GamesWindow:
    """Modal. result is None, or (games, copy?) once a button started something; the
    choices are written into settings."""

    def __init__(self, parent, settings, target):
        self.settings = settings
        self.result = None
        self.games = []
        self.rows = {}
        self.queue = queue.Queue()
        self.top = top = tk.Toplevel(parent)
        top.title("IDE64 games from singularcrew.hu")
        top.transient(parent)
        top.columnconfigure(0, weight=1)
        top.rowconfigure(1, weight=1)

        bar = ttk.Frame(top, padding=8)
        bar.grid(row=0, column=0, sticky="ew")
        bar.columnconfigure(1, weight=1)
        ttk.Label(bar, text="Find:").grid(row=0, column=0)
        self.filter = tk.StringVar()
        ttk.Entry(bar, textvariable=self.filter).grid(row=0, column=1, sticky="ew", padx=4)
        self.filter.trace_add("write", lambda *args: self.show())
        ttk.Button(bar, text="Select all", command=self.select_all).grid(row=0, column=2)

        box = ttk.Frame(top, padding=(8, 0))
        box.grid(row=1, column=0, sticky="nsew")
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(box, columns=("publisher", "size", "by", "pc"), height=20,
                                 selectmode="extended")
        for column, text, width in (("#0", "Game", 220), ("publisher", "Publisher", 230),
                                    ("size", "Size", 60), ("by", "IDE64 version by", 180),
                                    ("pc", "On this PC", 80)):
            self.tree.heading(column, text=text, anchor="w")
            self.tree.column(column, width=width, anchor="w")
        scroll = ttk.Scrollbar(box, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", lambda event: self._count())
        self.tree.bind("<Control-a>", lambda event: self.select_all() or "break")

        low = ttk.Frame(top, padding=8)
        low.grid(row=2, column=0, sticky="ew")
        low.columnconfigure(1, weight=1)
        ttk.Label(low, text="Keep the zips in:").grid(row=0, column=0, sticky="w")
        self.folder = tk.StringVar(value=settings["games_folder"])
        ttk.Entry(low, textvariable=self.folder).grid(row=0, column=1, sticky="ew", padx=4)
        ttk.Button(low, text="Browse…", command=self.browse).grid(row=0, column=2)
        ttk.Label(low, text="Copy to: " + (target or "no disk folder is open")).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=4)
        self.by_letter = tk.BooleanVar(value=settings["games_by_letter"])
        ttk.Checkbutton(low, variable=self.by_letter,
                        text="Put the games into folders A to Z").grid(
            row=2, column=0, columnspan=3, sticky="w")
        self.update = tk.BooleanVar(value=False)
        ttk.Checkbutton(low, variable=self.update,
                        text="Ask the site for newer versions of the zips that are here").grid(
            row=3, column=0, columnspan=3, sticky="w")
        self.status = tk.StringVar(value="Getting the list…")
        ttk.Label(low, textvariable=self.status).grid(row=4, column=0, columnspan=3, sticky="w",
                                                      pady=4)
        row = ttk.Frame(low)
        row.grid(row=5, column=0, columnspan=3, sticky="e")
        self.copy_button = ttk.Button(row, text="Download and copy to disk",
                                      command=lambda: self.done(True))
        self.copy_button.pack(side="left", padx=2)
        self.get_button = ttk.Button(row, text="Only download", command=lambda: self.done(False))
        self.get_button.pack(side="left", padx=2)
        ttk.Button(row, text="Close", command=top.destroy).pack(side="left", padx=2)
        self.can_copy = target is not None
        self._count()
        self.status.set("Getting the list…")
        top.bind("<Escape>", lambda event: top.destroy())

        threading.Thread(target=self._fetch, daemon=True).start()
        self._poll()
        top.grab_set()

    def _fetch(self):
        try:
            self.queue.put(ide64warez.fetch_list())
        except Exception as exc:  # no network, or the site is down: shown in the window
            self.queue.put(exc)

    def _poll(self):
        try:
            got = self.queue.get_nowait()
        except queue.Empty:
            self.timer = self.top.after(80, self._poll)
            return
        if isinstance(got, Exception):
            self.status.set("The list could not be read: %s" % got)
            return
        self.games = got
        self.show()

    def show(self):
        """The games that match the filter, all selected."""
        words = self.filter.get().lower().split()
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        folder = self.folder.get()
        for game in self.games:
            text = " ".join((game.title, game.publisher, game.by, "new" if game.new else ""))
            if all(w in text.lower() for w in words):
                here = os.path.exists(ide64warez.zip_path(folder, game))
                item = self.tree.insert("", "end", text=game.title, values=(
                    game.publisher, game.size, game.by,
                    "yes" if here else "new!" if game.new else ""))
                self.rows[item] = game
        self.select_all()
        self._count()

    def select_all(self):
        self.tree.selection_set(self.tree.get_children())

    def selected(self):
        chosen = set(self.tree.selection())
        return [game for item, game in self.rows.items() if item in chosen]

    def _count(self):
        n = len(self.selected())
        self.status.set("%d of %d games selected" % (n, len(self.games)))
        self.get_button.state(["!disabled" if n else "disabled"])
        self.copy_button.state(["!disabled" if n and self.can_copy else "disabled"])

    def browse(self):
        path = filedialog.askdirectory(parent=self.top, initialdir=self.folder.get())
        if path:
            self.folder.set(os.path.normpath(path))
            self.show()

    def done(self, copy):
        folder = self.folder.get().strip()
        if not os.path.isabs(folder):
            messagebox.showerror("HDD Copy", "Give a whole folder path for the zips.",
                                 parent=self.top)
            return
        self.settings.update(games_folder=folder, games_by_letter=self.by_letter.get())
        self.result = self.selected(), copy, self.update.get()
        self.top.destroy()
