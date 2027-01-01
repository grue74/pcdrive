# SPDX-License-Identifier: GPL-2.0-or-later
"""The software window of IDE64 ImageTool: the games and applications of the IDE64 Warez
site, to pick what goes to the disk. ide64warez.py downloads and unpacks it."""

import os
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import hdd_copy
import ide64warez


# section: (address, settings key of the zips' folder, settings key and text of the tickbox)
SECTIONS = {
    "Games": ("LIST_URL", "games_folder", "games_by_letter", "Put the games into folders A to Z"),
    "Applications": ("APPS_URL", "apps_folder", "apps_by_group",
                     "Put the applications into folders by kind (Assembler, Basic, …)")}
TICKED, UNTICKED = "\u2611 ", "\u2610 "  # before the names in the list



def size_text(size):
    return "%.1f MB" % (size / (1 << 20)) if size < 10 << 20 else "%d MB" % (size >> 20)


class GamesWindow:
    """Modal. result is None, or what a button started: (games, folder of the zips,
    copy?, options for WarezJob). The choices are written into settings."""

    def __init__(self, parent, settings, target, at_root, free=None):
        self.settings = settings
        self.result = None
        self.games = []
        self.rows = {}
        self.unticked = set()  # (section, zip name); everything else is ticked
        self.queue = queue.Queue()
        self.top = top = tk.Toplevel(parent)
        top.title("IDE64 software from singularcrew.hu")
        top.transient(parent)
        top.columnconfigure(0, weight=1)
        top.rowconfigure(1, weight=1)

        bar = ttk.Frame(top, padding=8)
        bar.grid(row=0, column=0, sticky="ew")
        bar.columnconfigure(1, weight=1)
        self.section = tk.StringVar(value="Games")
        kinds = ttk.Frame(bar)
        kinds.grid(row=0, column=0, padx=(0, 12))
        self.section_buttons = {}
        for name in SECTIONS:
            button = ttk.Radiobutton(kinds, text=name, value=name, variable=self.section,
                                     command=self.load)
            button.pack(side="left", padx=2)
            self.section_buttons[name] = button
        find = ttk.Frame(bar)
        find.grid(row=0, column=1, sticky="ew")
        find.columnconfigure(1, weight=1)
        ttk.Label(find, text="Find:").grid(row=0, column=0)
        self.filter = tk.StringVar()
        ttk.Entry(find, textvariable=self.filter).grid(row=0, column=1, sticky="ew", padx=4)
        self.filter.trace_add("write", lambda *args: self.show())
        self.only_new = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Only new ones", variable=self.only_new,
                        command=self.show).grid(row=0, column=2, padx=4)
        self.all_button = ttk.Button(bar, text="Untick all", command=self.tick_all)
        self.all_button.grid(row=0, column=3)

        box = ttk.Frame(top, padding=(8, 0))
        box.grid(row=1, column=0, sticky="nsew")
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(box, columns=("publisher", "size", "by", "pc"), height=20,
                                 selectmode="extended")
        for column, text, width in (("#0", "Name", 220), ("publisher", "Publisher, or what it is", 260),
                                    ("size", "Size", 60), ("by", "IDE64 version by", 180),
                                    ("pc", "On this PC", 80)):
            self.tree.heading(column, text=text, anchor="w")
            self.tree.column(column, width=width, anchor="w")
        scroll = ttk.Scrollbar(box, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<Button-1>", self._click)
        self.tree.bind("<space>", lambda event: self.toggle(self.tree.selection()) or "break")
        self.tree.bind("<Control-a>", lambda event: self.tree.selection_set(
            self.tree.get_children()) or "break")

        low = ttk.Frame(top, padding=8)
        low.grid(row=2, column=0, sticky="ew")
        low.columnconfigure(1, weight=1)
        ttk.Label(low, text="Keep the zips in:").grid(row=0, column=0, sticky="w")
        self.folder = tk.StringVar()
        ttk.Entry(low, textvariable=self.folder).grid(row=0, column=1, sticky="ew", padx=4)
        ttk.Button(low, text="Browse…", command=self.browse).grid(row=0, column=2)
        self.target, self.at_root = target, at_root
        self.free = free  # bytes there, when known
        self.goes_to = tk.StringVar()
        ttk.Label(low, textvariable=self.goes_to).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=4)
        self.sorted = tk.BooleanVar()
        self.sort_box = ttk.Checkbutton(low, variable=self.sorted)
        self.sort_box.grid(row=2, column=0, columnspan=3, sticky="w")
        self.update = tk.BooleanVar(value=False)
        ttk.Checkbutton(low, variable=self.update,
                        text="Ask the site for newer versions of the zips that are here").grid(
            row=3, column=0, columnspan=3, sticky="w")
        self.status = tk.StringVar()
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
        top.bind("<Escape>", lambda event: top.destroy())
        self.lists = {}  # section -> its games, once read
        self.fetching = set()
        self.load()
        for name in SECTIONS:  # the other one too, to tell what is new there
            self._get(name)
        self._poll()
        top.bind("<Destroy>", lambda event: event.widget is top and top.after_cancel(self.timer))
        top.grab_set()

    def load(self):
        """Shows the chosen section; its list is read from the site the first time."""
        section = self.section.get()
        _, folder, tick, text = SECTIONS[section]
        self.folder.set(self.settings[folder])
        self.sorted.set(self.settings[tick])
        self.sort_box.configure(text=text)
        target = self.target
        if target and self.at_root:
            name = ide64warez.GAMES_FOLDER if section == "Games" else ide64warez.APPS_FOLDER
            target = target.rstrip("/") + "/" + hdd_copy.disk_text(name)
        self.goes_to.set("Copy to: " + (target or "no disk folder is open"))
        self.games = self.lists.get(section, [])
        self.show()
        if section not in self.lists:
            self.status.set("Getting the list…")
            self._get(section)

    def _get(self, section):
        if section not in self.lists and section not in self.fetching:
            self.fetching.add(section)
            url = getattr(ide64warez, SECTIONS[section][0])
            threading.Thread(target=self._fetch, args=(section, url), daemon=True).start()

    def _is_new(self, section, game):
        here = section == self.section.get()
        folder = self.folder.get() if here else self.settings[SECTIONS[section][1]]
        return ide64warez.is_new(self.settings["known_software"][section], game, folder)

    def _fetch(self, section, url):
        try:
            self.queue.put((section, ide64warez.fetch_list(url)))
        except Exception as exc:  # no network, or the site is down: shown in the window
            self.queue.put((section, exc))

    def _poll(self):
        self.timer = self.top.after(80, self._poll)
        try:
            section, got = self.queue.get_nowait()
        except queue.Empty:
            return
        self.fetching.discard(section)
        if not isinstance(got, Exception):
            self.lists[section] = got
            known = self.settings.setdefault("known_software", {})
            ide64warez.learn(known.setdefault(section, {}), got)
            n = sum(self._is_new(section, game) for game in got)
            self.section_buttons[section].configure(
                text="%s (%d new)" % (section, n) if n else section)
        if section != self.section.get():
            return
        if isinstance(got, Exception):
            self.status.set("The list could not be read: %s" % got)
            return
        self.games = got
        self.show()

    def show(self):
        """The games that match the filter."""
        words = self.filter.get().lower().split()
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        folder = self.folder.get()
        section = self.section.get()
        for game in self.games:
            new = self._is_new(section, game)
            if self.only_new.get() and not new:
                continue
            text = " ".join((game.title, game.publisher, game.by, game.group, "new" if new else ""))
            if all(w in text.lower() for w in words):
                here = os.path.exists(ide64warez.zip_path(folder, game))
                item = self.tree.insert("", "end", text=self._mark(game) + game.title, values=(
                    ("%s: %s" % (game.group, game.publisher)) if game.group else game.publisher,
                    game.size, game.by,
                    "yes" if here else "new!" if new else ""))
                self.rows[item] = game
        self._count()

    def _key(self, game):
        return self.section.get(), game.zip_name

    def _mark(self, game):
        return UNTICKED if self._key(game) in self.unticked else TICKED

    def _click(self, event):
        # with Shift or Ctrl a click picks rows, for the space bar
        if not event.state & 5 and self.tree.identify_region(event.x, event.y) in ("tree", "cell"):
            self.toggle([self.tree.identify_row(event.y)])

    def toggle(self, items):
        self._tick(items, lambda game: self._key(game) in self.unticked)

    def tick_all(self):
        """Ticks the games in sight, or unticks them when all are ticked."""
        on = len(self.selected()) < len(self.rows)
        self._tick(self.rows, lambda game: on)

    def _tick(self, items, wanted):
        for item in items:
            game = self.rows[item]
            (self.unticked.discard if wanted(game) else self.unticked.add)(self._key(game))
            self.tree.item(item, text=self._mark(game) + game.title)
        self._count()

    def selected(self):
        """The ticked games in sight: what the filter hides is not taken."""
        return [game for game in self.rows.values() if self._key(game) not in self.unticked]

    def _count(self):
        n = len(self.selected())
        if self.only_new.get() and self.games and not self.rows:
            self.status.set("Nothing new, or nothing new that matches")
        else:
            text = "%d of %d ticked%s" % (
                n, len(self.rows), "" if len(self.rows) == len(self.games)
                else " (%d in the whole list)" % len(self.games))
            if n:
                need = ide64warez.room_needed(self.selected())
                text += ": about %s on the disk" % size_text(need)
                if self.free is not None:
                    text += ", which has %s free%s" % (
                        size_text(self.free), "" if need < self.free else ". They don't all fit!")
            self.status.set(text)
        self.all_button.configure(text="Untick all" if n and n == len(self.rows) else "Tick all")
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
            messagebox.showerror("IDE64 ImageTool", "Give a whole folder path for the zips.",
                                 parent=self.top)
            return
        into_root = False
        if copy and self.at_root:
            section = self.section.get()
            name = hdd_copy.disk_text(ide64warez.GAMES_FOLDER if section == "Games"
                                      else ide64warez.APPS_FOLDER)
            answer = messagebox.askyesnocancel(
                "IDE64 ImageTool", "The root of %s is open. Put the %s into the folder %s?\n\n"
                "Yes: into that folder (it is made when it isn't there).\n"
                "No: straight into the root, each in a folder of its own."
                % (self.target, section.lower(), name), default="yes", parent=self.top)
            if answer is None:
                return
            into_root = not answer
        _, folder_key, tick, _ = SECTIONS[self.section.get()]
        self.settings.update({folder_key: folder, tick: self.sorted.get()})
        option = "by_letter" if tick == "games_by_letter" else "by_group"
        self.result = self.selected(), folder, copy, {option: self.sorted.get(),
                                                      "update": self.update.get(),
                                                      "into_root": into_root}
        self.top.destroy()
