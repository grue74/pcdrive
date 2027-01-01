# SPDX-License-Identifier: GPL-2.0-or-later
"""The window for the plugins of the IDE64 file manager (the IDE64 plugin tool, now a
part of IDE64 ImageTool)."""

import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import plugincore as core
from keysgui import KeysWindow

ON, OFF = "\u2611", "\u2610"
HELP = ("KEY RETURN, 2, 3 or 4  \u2022  FILE \"plugin\"  \u2022  MATCH \"*.SID\" (name) \"*,SID\" (file type)"
        "  \u2022  PRIO 0-4, higher is tried first  \u2022  {c1} = any character code")


def open_folder(path):
    if sys.platform == "win32":
        os.startfile(path)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])


class Window:
    """root: a window of its own. disk: hdd_plugins.PluginDisk. new_folder(path) opens
    the window again with another folder."""

    def __init__(self, root, folder, disk, new_folder):
        self.root = root
        self.disk, self.new_folder = disk, new_folder
        self.update_job = None
        self.project = core.Project(folder)
        self.project.save_settings()
        self.release = None  # the one shown in the editor
        self.save_job = None
        self.result = None
        root.title("IDE64 file manager plugins")
        root.minsize(900, 560)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.build_widgets()
        self.fill_list()
        self.answers = queue.Queue()  # from the thread that looks for updates
        if self.project.check_at_start:
            threading.Thread(target=self.look_for_updates, daemon=True).start()
            self.poll_updates()
        root.bind("<Destroy>", self.destroyed)

    def destroyed(self, event):
        if event.widget is self.root and self.update_job:
            self.root.after_cancel(self.update_job)

    # --- updates ---

    def look_for_updates(self):
        try:
            self.answers.put(core.list_downloads())
        except Exception:  # offline or a changed site: the download window tells why
            self.answers.put(None)

    def poll_updates(self):
        try:
            found = self.answers.get_nowait()
        except queue.Empty:
            self.update_job = self.root.after(200, self.poll_updates)
            return
        self.update_job = None
        if found:
            self.show_updates(core.download_states(found, self.project))

    def show_updates(self, states):
        count = sum(s in (core.UPDATE, core.CHANGED) for s in states.values())
        self.download_button.configure(text="Download plugins..." if not count else
                                       "Download plugins (%d update%s)..." % (count, "s"[:count != 1]))

    # --- layout ---

    def build_widgets(self):
        root = self.root
        bar = ttk.Frame(root, padding=(8, 8, 8, 4))
        bar.pack(fill="x")
        self.download_button = ttk.Button(bar, text="Download plugins...", command=self.download)
        self.download_button.pack(side="left")
        ttk.Button(bar, text="Open plugins folder",
                   command=lambda: open_folder(self.project.plugins_dir)).pack(side="left", padx=6)
        ttk.Button(bar, text="Rescan", command=self.rescan).pack(side="left")
        ttk.Button(bar, text="Another folder...", command=self.change_folder).pack(side="left", padx=6)
        ttk.Button(bar, text="Function keys...", command=self.function_keys).pack(side="left")
        self.put_button = ttk.Button(bar, text="Put on the disk...", command=self.put_on_disk)
        self.put_button.pack(side="right")
        self.build_button = ttk.Button(bar, text="Make zip...", command=self.make_zip)
        self.build_button.pack(side="right", padx=6)
        self.docs = tk.BooleanVar(value=self.project.docs)
        ttk.Checkbutton(bar, text="Include documentation", variable=self.docs,
                        command=self.docs_changed).pack(side="right", padx=10)

        # packed before the panes, so that a small window keeps it
        bottom = ttk.Frame(root, padding=(8, 4, 8, 8))
        bottom.pack(side="bottom", fill="x")
        line = ttk.Frame(bottom)
        line.pack(fill="x")
        ttk.Label(line, text="Config size:").pack(side="left")
        self.size_bar = ttk.Progressbar(line, maximum=core.MAX_MAN_USR, length=220)
        self.size_bar.pack(side="left", padx=6)
        self.size_text = ttk.Label(line)
        self.size_text.pack(side="left")
        self.tried = ttk.Label(line)
        self.tried.pack(side="right")
        self.try_name = tk.StringVar(value="tune.sid,prg")
        ttk.Entry(line, textvariable=self.try_name, width=24).pack(side="right", padx=6)
        ttk.Label(line, text="Try a file name:").pack(side="right")
        self.try_name.trace_add("write", lambda *_: self.show_tried())
        self.messages = tk.Text(bottom, height=5, wrap="word", state="disabled", relief="flat",
                                font="TkDefaultFont",
                                background=ttk.Style().lookup("TFrame", "background") or "SystemButtonFace")
        self.messages.tag_configure("error", foreground="#b00020")
        self.messages.pack(fill="x", pady=(6, 0))

        panes = ttk.PanedWindow(root, orient="horizontal")
        panes.pack(fill="both", expand=True, padx=8)
        left = ttk.Frame(panes)
        self.list = ttk.Treeview(left, columns=("use", "name", "release"), show="headings",
                                 selectmode="browse")
        for column, text, width, stretch in (("use", "Use", 40, False), ("name", "Plugin", 90, False),
                                             ("release", "Release", 200, True)):
            self.list.heading(column, text=text, anchor="w" if column != "use" else "center")
            self.list.column(column, width=width, stretch=stretch,
                             anchor="w" if column != "use" else "center")
        scroll = ttk.Scrollbar(left, command=self.list.yview)
        self.list.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.list.pack(fill="both", expand=True)
        self.list.bind("<<TreeviewSelect>>", self.selected)
        self.list.bind("<Button-1>", self.clicked)
        self.list.bind("<space>", self.toggle_selected)
        panes.add(left, weight=2)

        tabs = ttk.Notebook(panes)
        config = ttk.Frame(tabs, padding=6)
        head = ttk.Frame(config)
        head.pack(fill="x")
        self.title = ttk.Label(head)
        self.title.pack(side="left")
        self.restore = ttk.Button(head, text="Restore default", command=self.restore_default)
        self.restore.pack(side="right")
        help_text = ttk.Label(config, text=HELP, wraplength=520, justify="left")
        help_text.pack(side="bottom", fill="x", pady=(4, 0))
        help_text.bind("<Configure>", lambda e: help_text.configure(wraplength=max(e.width - 4, 100)))
        self.editor = self.text_box(config)
        self.editor.configure(undo=True)
        self.editor.bind("<<Modified>>", self.edited)
        tabs.add(config, text="Config")
        docs = ttk.Frame(tabs, padding=6)
        self.doc_text = self.text_box(docs)
        tabs.add(docs, text="Documentation")
        order = ttk.Frame(tabs, padding=6)
        self.order = self.text_box(order)
        tabs.add(order, text="All keys")
        panes.add(tabs, weight=3)

    @staticmethod
    def text_box(parent):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True, pady=(4, 0))
        box = tk.Text(frame, font=("Consolas", 10), wrap="none", width=60, height=16)
        scroll = ttk.Scrollbar(frame, command=box.yview)
        box.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        box.pack(fill="both", expand=True)
        return box

    @staticmethod
    def set_text(box, text, read_only=True):
        box.configure(state="normal")
        box.delete("1.0", "end")
        box.insert("1.0", text)
        if read_only:
            box.configure(state="disabled")

    # --- the list ---

    def fill_list(self):
        keep = self.release.zip_name if self.release else None
        self.list.delete(*self.list.get_children())
        for r in self.project.releases:
            self.list.insert("", "end", iid=r.zip_name, values=self.row(r))
        self.release = None
        names = [r.zip_name for r in self.project.releases]
        if names:
            pick = keep if keep in names else names[0]
            self.list.selection_set(pick)
            self.list.see(pick)
        else:
            self.show_release(None)
        self.refresh()

    def row(self, r):
        return (ON if self.project.is_enabled(r) else OFF, r.id,
                r.zip_name + ("  (edited)" if self.project.is_edited(r) else ""))

    def by_name(self, name):
        return next((r for r in self.project.releases if r.zip_name == name), None)

    def clicked(self, event):
        if self.list.identify_column(event.x) == "#1" and self.list.identify_row(event.y):
            self.toggle(self.by_name(self.list.identify_row(event.y)))

    def toggle_selected(self, _event):
        if self.release:
            self.toggle(self.release)
        return "break"

    def toggle(self, release):
        self.save_config()
        replaced = self.project.enable(release, not self.project.is_enabled(release))
        self.refresh()
        if replaced:
            self.say(["%s replaces %s" % (release.zip_name, ", ".join(r.zip_name for r in replaced))])

    def selected(self, _event):
        chosen = self.list.selection()
        release = self.by_name(chosen[0]) if chosen else None
        if release is not self.release:
            self.save_config()
            self.show_release(release)

    def show_release(self, release):
        self.release = release
        self.editor.configure(state="normal")
        self.set_text(self.editor, self.project.config(release) if release else
                      "No plugins yet.\n\nUse \"Download plugins\", or put release zips in the\n"
                      "plugins folder and press Rescan.", read_only=not release)
        self.editor.edit_reset()
        self.editor.edit_modified(False)
        self.show_title()
        docs = "\n\n".join("=== %s ===\n\n%s" % (
            name, data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").decode("latin-1"))
            for name, data in release.docs.items()) if release else ""
        self.set_text(self.doc_text, docs or "No documentation in this release.")

    def show_title(self):
        r = self.release
        self.title.configure(text="" if not r else "%s   %s" % (
            ", ".join(core.from_petscii(f) for f in r.plugins) if len(r.plugins) < 7
            else "%d plugin files" % len(r.plugins), r.note))
        self.restore.configure(state="normal" if r and self.project.is_edited(r) else "disabled")

    # --- editing ---

    def edited(self, _event):
        if self.editor.edit_modified():
            self.editor.edit_modified(False)
            if self.release:
                if self.save_job:
                    self.root.after_cancel(self.save_job)
                self.save_job = self.root.after(400, self.save_and_refresh)

    def save_config(self):
        """Store what is in the editor, when it was changed since the last time."""
        if self.save_job:
            self.root.after_cancel(self.save_job)
            self.save_job = None
            if self.release:
                self.project.set_config(self.release, self.editor.get("1.0", "end-1c"))

    def save_and_refresh(self):
        try:
            self.save_config()
        except OSError as e:
            messagebox.showerror("Config not saved", str(e), parent=self.root)
        self.show_title()
        self.refresh()

    def restore_default(self):
        if self.release and messagebox.askokcancel(
                "Restore default", "Replace your config of %s with the default?" % self.release.zip_name,
                parent=self.root):
            if self.save_job:
                self.root.after_cancel(self.save_job)
                self.save_job = None
            self.project.set_config(self.release, self.release.default_config)
            self.show_release(self.release)
            self.refresh()

    # --- the result ---

    def refresh(self):
        for r in self.project.releases:
            self.list.item(r.zip_name, values=self.row(r))
        self.result = result = self.project.result()
        size = len(result.man_usr)
        self.size_bar.configure(value=min(size, core.MAX_MAN_USR))
        self.size_text.configure(text="%d of %d bytes" % (size, core.MAX_MAN_USR),
                                 foreground="#b00020" if size > core.MAX_MAN_USR else "")
        for button in (self.build_button, self.put_button):
            button.configure(state="normal" if result.releases and not result.errors else "disabled")
        lines = []
        for key in core.KEYS:
            lines.append("KEY %s" % key)
            lines += ["  %-18s %s" % (core.from_petscii(e.pattern), core.from_petscii(e.file))
                      for e in result.by_key[key]] or ["  (nothing)"]
            lines.append("")
        self.set_text(self.order, "\n".join(lines))
        self.show_tried()
        self.say()

    def say(self, extra=()):
        box = self.messages
        box.configure(state="normal")
        box.delete("1.0", "end")
        for text in self.result.errors:
            box.insert("end", text + "\n", "error")
        notes = list(extra) + self.result.warnings + [
            "%s is not used: %s" % bad for bad in self.project.bad]
        if self.result.boot:
            notes.append("BOOT with your function keys goes along: it replaces the BOOT on the disk")
        box.insert("end", "\n".join(notes) or ("" if self.result.errors else "Ready to put on the disk."))
        box.configure(state="disabled")

    def show_tried(self):
        try:
            hits = core.try_name(self.result.by_key, self.try_name.get())
            text = "   ".join("%s: %s" % (key, core.from_petscii(e.file) if e else "-")
                              for key, e in hits.items())
        except core.ConfigError as e:
            text = str(e)
        self.tried.configure(text=text)

    def docs_changed(self):
        self.project.docs = self.docs.get()
        self.project.save_settings()
        self.refresh()

    def rescan(self):
        self.save_config()
        self.project.scan()
        self.project.save_settings()
        self.fill_list()
        self.say(self.project.news)

    def make_zip(self):
        self.save_and_refresh()
        if self.result.errors:
            return
        path = filedialog.asksaveasfilename(
            parent=self.root, title="Make zip", defaultextension=".zip",
            initialdir=self.project.folder, initialfile="ide64-plugins.zip",
            filetypes=[("Zip file", "*.zip")])
        if not path:
            return
        if os.path.normcase(os.path.dirname(os.path.abspath(path))) == \
                os.path.normcase(os.path.abspath(self.project.plugins_dir)):
            messagebox.showerror("Make zip", "Choose another folder: the plugins folder is for releases.",
                                 parent=self.root)
            return
        try:
            self.result.write_zip(path)
        except (core.ConfigError, OSError) as e:
            messagebox.showerror("Make zip", str(e), parent=self.root)
            return
        messagebox.showinfo("Make zip", "Made %s\n\nCopy its contents to the root of partition 1 on the "
                            "IDE64's system drive, then start the file manager with MAN!" % path, parent=self.root)

    def put_on_disk(self):
        self.save_and_refresh()
        if not self.result.errors:
            self.disk.put(self.result.files(), self.project.folder, self.root)

    def change_folder(self):
        path = filedialog.askdirectory(
            parent=self.root, title="The folder for the plugins and your configs",
            initialdir=self.project.folder)
        if path and os.path.normpath(path) != os.path.normpath(self.project.folder):
            if self.close():
                self.new_folder(os.path.normpath(path))

    def function_keys(self):
        self.save_config()
        return KeysWindow(self)

    def download(self):
        self.save_config()
        DownloadWindow(self)

    def close(self):
        """True when the window is closed."""
        try:
            self.save_config()
            self.project.save_settings()
        except OSError as e:
            if not messagebox.askokcancel("Not saved", "%s\n\nClose anyway?" % e, parent=self.root):
                return False
        self.root.destroy()
        return True


class DownloadWindow:
    """The releases on the IDE64 Warez site; the ones not here yet are selected."""

    def __init__(self, owner):
        self.owner, self.folder = owner, owner.project.plugins_dir
        self.answers = queue.Queue()  # from the network thread
        self.found = {}
        self.top = top = tk.Toplevel(owner.root)
        top.title("Download plugins")
        top.geometry("760x480")
        top.transient(owner.root)
        top.grab_set()
        low = ttk.Frame(top, padding=8)
        low.pack(side="bottom", fill="x")
        self.status = ttk.Label(low, text="Reading %s" % core.DOWNLOAD_PAGE)
        self.status.pack(side="left")
        ttk.Button(low, text="Close", command=top.destroy).pack(side="right")
        self.button = ttk.Button(low, text="Download selected", command=self.start, state="disabled")
        self.button.pack(side="right", padx=6)
        self.check = tk.BooleanVar(value=owner.project.check_at_start)
        ttk.Checkbutton(top, text="Look for updates when the plugin window opens", variable=self.check,
                        command=self.check_changed).pack(side="bottom", anchor="w", padx=8)
        self.list = ttk.Treeview(top, columns=("title", "text", "state"), show="headings",
                                 selectmode="extended")
        for column, text, width in (("title", "Release", 190), ("text", "What it does", 440),
                                    ("state", "", 90)):
            self.list.heading(column, text=text, anchor="w")
            self.list.column(column, width=width, stretch=column == "text")
        self.list.pack(fill="both", expand=True, padx=8, pady=(8, 0))
        self.run(lambda: self.answers.put(("list", core.list_downloads())))
        self.poll()
        top.bind("<Destroy>", lambda event: event.widget is top and top.after_cancel(self.timer))

    def run(self, work):
        def job():
            try:
                work()
            except Exception as e:  # no network, a changed site: shown in the window
                self.answers.put(("failed", str(e)))
        threading.Thread(target=job, daemon=True).start()

    def check_changed(self):
        self.owner.project.check_at_start = self.check.get()
        self.owner.project.save_settings()

    def show_states(self):
        states = core.download_states(self.found.values(), self.owner.project)
        for name, state in states.items():
            self.list.set(name, "state", state)
        self.owner.show_updates(states)
        return states

    def poll(self):
        if not self.top.winfo_exists():
            return
        while True:
            try:
                what, value = self.answers.get_nowait()
            except queue.Empty:
                break
            if what == "list":
                for d in value:
                    self.found[d.zip_name] = d
                    self.list.insert("", "end", iid=d.zip_name, values=(d.title, d.text, ""))
                states = self.show_states()
                wanted = [n for n, s in states.items() if s in (core.NEW, core.UPDATE, core.CHANGED)]
                self.list.selection_set(wanted)
                if wanted:
                    self.list.see(wanted[0])
                self.status.configure(text="%d releases: %d updates, %d not downloaded yet" % (
                    len(value), sum(s in (core.UPDATE, core.CHANGED) for s in states.values()),
                    sum(s == core.NEW for s in states.values())))
                self.button.configure(state="normal")
            elif what == "got":
                self.owner.project.site_dates[value] = self.found[value].date
                self.list.set(value, "state", core.HERE)
                self.status.configure(text="Downloaded %s" % value)
            else:
                self.status.configure(text="Failed: %s" % value if what == "failed" else value)
                self.button.configure(state="normal" if self.found else "disabled")
                self.owner.rescan()
                if self.found:
                    self.show_states()
        self.timer = self.top.after(100, self.poll)

    def start(self):
        chosen = [self.found[n] for n in self.list.selection()]
        if not chosen:
            return
        self.button.configure(state="disabled")

        def work():
            for d in chosen:
                core.fetch(d, self.folder)
                self.answers.put(("got", d.zip_name))
            self.answers.put(("done", "Downloaded %d releases" % len(chosen)))
        self.run(work)
