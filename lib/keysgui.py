# SPDX-License-Identifier: GPL-2.0-or-later
"""The window that sets the function keys."""

import os
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import functionkeys as fk
from plugincore import ConfigError, _write

ABOUT = ("The IDE64 runs BOOT from the root of partition 1 on the system drive when it starts. In its "
         "setup, turn on \"Function keys\" and set \"Start boot file\" to Power on or Always.\n"
         "Upper and lower case are both the normal C64 letters. {c1} is any character code: {c1} is "
         "shift+A, as in the short form M{c1} for MAN, and {93} clears the screen.")


class KeysWindow:
    def __init__(self, owner):
        self.owner, self.project = owner, owner.project
        self.top = top = tk.Toplevel(owner.root)
        top.title("Function keys")
        top.transient(owner.root)
        top.grab_set()
        top.protocol("WM_DELETE_WINDOW", self.close)
        bar = ttk.Frame(top, padding=8)
        bar.pack(fill="x")
        ttk.Button(bar, text="Open a BOOT file...", command=self.open).pack(side="left")
        ttk.Button(bar, text="IDEDOS defaults", command=self.defaults).pack(side="left", padx=6)
        ttk.Button(bar, text="Read from the disk", command=self.read_disk).pack(side="left")
        self.save_button = ttk.Button(bar, text="Save BOOT...", command=self.save)
        self.save_button.pack(side="right")
        self.put_button = ttk.Button(bar, text="Put on the disk...", command=self.put)
        self.put_button.pack(side="right", padx=6)

        grid = ttk.Frame(top, padding=(8, 0))
        grid.pack(fill="both", expand=True)
        grid.columnconfigure(1, weight=1)
        ttk.Label(grid, text="Text to type").grid(row=0, column=1, sticky="w")
        ttk.Label(grid, text="Press RETURN").grid(row=0, column=2, padx=8)
        self.texts, self.enters = [], []
        for i, name in enumerate(fk.NAMES):
            text, enter = tk.StringVar(), tk.BooleanVar()
            ttk.Label(grid, text=name).grid(row=i + 1, column=0, padx=(0, 8))
            entry = ttk.Entry(grid, textvariable=text, font=("Consolas", 10), width=70)
            entry.grid(row=i + 1, column=1, sticky="ew", pady=2)
            ttk.Checkbutton(grid, variable=enter).grid(row=i + 1, column=2)
            self.texts.append(text)
            self.enters.append(enter)
            if not i:
                entry.focus_set()

        low = ttk.Frame(top, padding=8)
        low.pack(fill="x")
        line = ttk.Frame(low)
        line.pack(fill="x")
        ttk.Label(line, text="Room used:").pack(side="left")
        self.bar = ttk.Progressbar(line, maximum=fk.MAX_CHARS, length=220)
        self.bar.pack(side="left", padx=6)
        self.count = ttk.Label(line)
        self.count.pack(side="left")
        self.in_zip = tk.BooleanVar(value=self.project.boot_in_zip)
        ttk.Checkbutton(low, text="Put BOOT with the plugins too, in the zip and on the disk (it replaces the BOOT there)",
                        variable=self.in_zip, command=self.changed).pack(anchor="w", pady=(8, 4))
        self.message = ttk.Label(low, wraplength=640, justify="left")
        self.message.pack(fill="x")
        ttk.Label(low, text=ABOUT, wraplength=640, justify="left").pack(fill="x", pady=(8, 0))
        self.show(self.project.keys)
        for variable in self.texts + self.enters:
            variable.trace_add("write", lambda *_: self.changed())

    def keys(self):
        return [(t.get(), bool(e.get())) for t, e in zip(self.texts, self.enters)]

    def show(self, keys, notes=()):
        self.filling = True
        for (text, enter), t, e in zip(keys, self.texts, self.enters):
            t.set(text)
            e.set(enter)
        self.filling = False
        self.changed(notes)

    def changed(self, notes=()):
        if self.filling:
            return
        self.project.keys, self.project.boot_in_zip = self.keys(), self.in_zip.get()
        errors, warnings = fk.problems(self.project.keys)
        try:
            used = fk.size(self.project.keys)
            self.bar.configure(value=min(used, fk.MAX_CHARS))
            self.count.configure(text="%d of %d characters" % (used, fk.MAX_CHARS),
                                 foreground="#b00020" if used > fk.MAX_CHARS else "")
        except ConfigError:
            self.count.configure(text="")
        self.message.configure(text="\n".join(errors + warnings + list(notes)),
                               foreground="#b00020" if errors else "")
        for button in (self.save_button, self.put_button):
            button.configure(state="disabled" if errors else "normal")

    def open(self):
        path = filedialog.askopenfilename(parent=self.top, title="Open a BOOT file", filetypes=[
            ("BASIC programs", ("*.prg", "*,prg")), ("All files", "*")])
        if path:
            self.load(path)

    def load(self, path):
        try:
            with open(path, "rb") as f:
                self.read(f.read(65536), os.path.basename(path))
        except OSError as e:
            messagebox.showerror("Open a BOOT file", str(e), parent=self.top)

    def read(self, data, name):
        try:
            keys, notes = fk.read_boot(data)
        except ConfigError as e:
            messagebox.showerror("Open a BOOT file", str(e), parent=self.top)
            return
        self.show(keys, notes or ["Read the keys from %s" % name])

    def read_disk(self):
        problem, data = self.owner.disk.problem(), None
        if not problem:
            try:
                data = self.owner.disk.boot()
                problem = None if data is not None else "There is no BOOT on partition 1 of the disk."
            except (OSError, ValueError) as e:
                problem = str(e)
        if problem:
            messagebox.showerror("Read from the disk", problem, parent=self.top)
        else:
            self.read(data, "the disk")

    def put(self):
        self.owner.disk.put({"boot,prg": fk.make_boot(self.keys())}, self.project.folder, self.top)

    def defaults(self):
        if messagebox.askokcancel("IDEDOS defaults", "Replace all eight keys with the ones IDEDOS has?",
                                  parent=self.top):
            self.show(fk.DEFAULTS)

    def save(self):
        path = filedialog.asksaveasfilename(parent=self.top, title="Save BOOT", initialfile="boot,prg",
                                            initialdir=self.project.folder)
        if path:
            try:
                _write(path, fk.make_boot(self.keys()))
            except (ConfigError, OSError) as e:
                messagebox.showerror("Save BOOT", str(e), parent=self.top)
                return
            messagebox.showinfo("Save BOOT", "Saved %s\n\nCopy it to the root of partition 1 on the "
                                "IDE64's system drive, as BOOT with type PRG." % path, parent=self.top)

    def close(self):
        try:
            self.project.save_settings()
        except OSError as e:
            messagebox.showerror("Keys not saved", str(e), parent=self.top)
        self.top.destroy()
        self.owner.refresh()
