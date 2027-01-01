#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""IDE64 ImageTool window: copy files between this PC and an IDE64 disk image (.hdd).

The PC's files are on the left, the disk's on the right. The copying itself is in
hdd_copy.py and runs in a thread of its own.

    hdd_gui.py                  open the window, with the last disk
    hdd_gui.py ide64.hdd        open it with this disk

Settings are kept in ide64imagetool.json, beside PC Drive's own settings.
"""

import argparse
import json
import os
import queue
import sys
import threading
import time
import webbrowser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk
except ImportError:  # pragma: no cover - depends on the system
    sys.exit("hdd_gui needs tkinter. On Debian or Ubuntu: sudo apt install python3-tk")

import hdd_check  # noqa: E402
import hdd_copy  # noqa: E402
import hdd_new  # noqa: E402
import hdd_plugins  # noqa: E402
import ide64warez  # noqa: E402
import plugingui  # noqa: E402
import warez_gui  # noqa: E402
from cfs_image import CfsError  # noqa: E402
from pcdrive_gui import default_settings_path as pcdrive_settings_path  # noqa: E402
from pcdrive_gui import human_bytes, save_settings, store_python_copy  # noqa: E402

APP_NAME = "IDE64 ImageTool"
MAX_LOG_LINES = 5000


def default_settings_path():
    return os.path.join(os.path.dirname(pcdrive_settings_path()), "ide64imagetool.json")


def load_settings(path):
    settings = {"image": "", "folder": os.path.expanduser("~"), "plain": False, "split": True,
                "song_lengths": False,
                "games_folder": os.path.join(os.path.expanduser("~"), "Downloads", "IDE64 games"),
                "games_by_letter": False, "apps_by_group": True,
                "known_software": {},  # section -> what ide64warez.learn() notes
                "apps_folder": os.path.join(os.path.expanduser("~"), "Downloads", "IDE64 apps"),
                "plugins_folder": os.path.join(os.path.expanduser("~"), "Downloads",
                                               "IDE64 plugins"),
                "geometry": ""}
    if not os.path.exists(path):
        # the program was called HDD Copy at first
        old = os.path.join(os.path.dirname(path), "hddcopy.json")
        path = store_python_copy(path) or (old if os.path.exists(old) else path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return settings
    if isinstance(data, dict):
        settings.update((k, v) for k, v in data.items()
                        if k in settings and isinstance(v, type(settings[k])))
    return settings


def date_text(when):
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(when)) if when else ""
    except (OSError, OverflowError, ValueError):
        return ""


class Pane(ttk.LabelFrame):
    """A path line and a list of files; rows are (key, name, type, size, date, folder?)."""

    def __init__(self, parent, title, on_open, on_up):
        ttk.LabelFrame.__init__(self, parent, text=title, padding=6)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self.bar = ttk.Frame(self)
        self.bar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        self.up = ttk.Button(self.bar, text="Up", width=5, command=on_up)
        self.up.pack(side="left")
        self.path = tk.StringVar()
        self.entry = ttk.Entry(self.bar, textvariable=self.path)
        self.entry.pack(side="left", fill="x", expand=True, padx=4)
        self.tree = ttk.Treeview(self, columns=("type", "size", "date"), selectmode="extended",
                                 height=18)
        for column, text, width, anchor in (("#0", "Name", 210, "w"), ("type", "Type", 50, "w"),
                                            ("size", "Size", 90, "e"), ("date", "Date", 120, "w")):
            self.tree.heading(column, text=text, anchor=anchor)
            self.tree.column(column, width=width, anchor=anchor, stretch=column == "#0")
        self.tree.tag_configure("hidden", foreground="#888888")
        scroll = ttk.Scrollbar(self, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=1, column=0, sticky="nsew")
        scroll.grid(row=1, column=1, sticky="ns")
        self.status = tk.StringVar()
        ttk.Label(self, textvariable=self.status).grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.rows = {}
        self.on_open = on_open
        self.tree.bind("<Double-1>", self._double)
        self.tree.bind("<Return>", lambda event: self._open(self.tree.focus()))
        self.tree.bind("<BackSpace>", lambda event: on_up())
        self.tree.bind("<Control-a>", self._select_all)

    def _double(self, event):
        self._open(self.tree.identify_row(event.y))

    def _open(self, item):
        if item in self.rows and self.rows[item][5]:
            self.on_open(self.rows[item][0])

    def _select_all(self, event):
        self.tree.selection_set(self.tree.get_children())
        return "break"

    def fill(self, rows, hidden=()):
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        for row in sorted(rows, key=lambda r: (not r[5], r[1].lower())):
            key, name, typ, size, date, folder = row
            item = self.tree.insert("", "end", text=name + ("/" if folder else ""),
                                    values=(typ, "" if folder else "{:,}".format(size), date),
                                    tags=("hidden",) if key in hidden else ())
            self.rows[item] = row

    def selected(self):
        return [self.rows[item][0] for item in self.tree.selection() if item in self.rows]


class App:
    def __init__(self, root, settings_path, image=None):
        self.root = root
        self.settings_path = settings_path
        self.settings = load_settings(settings_path)
        self.disk = None
        self.place = ()
        self.folder = self.settings["folder"]
        self.job = None
        self.job_info = None  # what the job is doing, for the status line
        self.job_done = None
        self.checker = None  # the disk check's window
        self.plugins = None  # the plugin window (plugingui.Window)
        self.queue = queue.Queue()  # from the job's thread
        root.title(APP_NAME)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._build()
        if self.settings["geometry"]:
            try:
                root.geometry(self.settings["geometry"])
            except tk.TclError:
                pass
        if not os.path.isdir(self.folder):
            self.folder = os.path.expanduser("~")
        self.show_pc()
        image = image or self.settings["image"]
        if image and (os.path.exists(image) or image != self.settings["image"]):
            self.open_disk(image)
        else:
            self.show_disk()
        self._poll()

    def _build(self):
        root = self.root
        # from the web, so not among the open disk's own buttons
        top = ttk.Frame(root, padding=(8, 8, 8, 0))
        top.pack(fill="x")
        self.games_button = ttk.Button(top, text="Get IDE64 software…", command=self.get_games)
        self.games_button.pack(side="left")
        ttk.Label(top, text="Games and applications from the IDE64 Warez site:").pack(
            side="left", padx=(8, 4))
        self.site = ttk.Label(top, text=ide64warez.SITE_URL, foreground="#0050b0", cursor="hand2")
        self.site.pack(side="left")
        self.site.bind("<Button-1>", lambda event: webbrowser.open(ide64warez.SITE_URL))
        self.plugins_button = ttk.Button(top, text="File manager plugins…",
                                         command=self.open_plugins)
        self.plugins_button.pack(side="right")
        main = ttk.Frame(root, padding=8)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1, uniform="pane")
        main.columnconfigure(2, weight=1, uniform="pane")
        main.rowconfigure(0, weight=1)

        self.pc = Pane(main, "This PC", self.enter_pc, self.up_pc)
        self.pc.grid(row=0, column=0, sticky="nsew")
        self.pc.entry.bind("<Return>", lambda event: self.enter_pc(self.pc.path.get().strip()))
        self.browse = ttk.Button(self.pc.bar, text="Browse…", command=self.browse_pc)
        self.browse.pack(side="left")

        middle = ttk.Frame(main, padding=6)
        middle.grid(row=0, column=1)
        self.to_disk = ttk.Button(middle, text="Copy to disk →", command=self.copy_in)
        self.to_disk.pack(fill="x", pady=4)
        self.to_pc = ttk.Button(middle, text="← Copy to PC", command=self.copy_out)
        self.to_pc.pack(fill="x", pady=4)

        self.hdd = Pane(main, "IDE64 disk", self.enter_disk, self.up_disk)
        self.hdd.grid(row=0, column=2, sticky="nsew")
        self.hdd.entry.configure(state="readonly")
        self.open_button = ttk.Button(self.hdd.bar, text="Open disk…", command=self.browse_disk)
        self.open_button.pack(side="left")
        self.new_button = ttk.Button(self.hdd.bar, text="New disk…", command=self.new_disk)
        self.new_button.pack(side="left", padx=(4, 0))
        tools = ttk.Frame(self.hdd)
        tools.grid(row=3, column=0, sticky="w", pady=(4, 0))
        self.new_folder = ttk.Button(tools, text="New folder…", command=self.make_folder)
        self.new_folder.pack(side="left")
        self.delete = ttk.Button(tools, text="Delete…", command=self.remove)
        self.delete.pack(side="left", padx=4)
        self.check_button = ttk.Button(tools, text="Check disk…", command=self.check_disk)
        self.check_button.pack(side="left")

        bottom = ttk.Frame(main)
        bottom.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        bottom.columnconfigure(1, weight=1)
        self.plain = tk.BooleanVar(value=self.settings["plain"])
        ttk.Checkbutton(bottom, variable=self.plain,
                        text="Copy capitals to the disk as unshifted letters "
                             "(easier to type on the C64)").grid(
            row=0, column=0, columnspan=2, sticky="w")
        self.split = tk.BooleanVar(value=self.settings["split"])
        ttk.Checkbutton(bottom, variable=self.split,
                        text="Split folders of more than %d entries by first letter "
                             "(IDE64 Manager shows no more)" % hdd_copy.SPLIT_LIMIT).grid(
            row=1, column=0, columnspan=2, sticky="w")
        self.song_lengths = tk.BooleanVar(value=self.settings["song_lengths"])
        ttk.Checkbutton(bottom, variable=self.song_lengths,
                        text="HVSC: put the song lengths into the SID files "
                             "(from its DOCUMENTS folder)").grid(
            row=2, column=0, columnspan=2, sticky="w")
        self.refresh_button = ttk.Button(bottom, text="Refresh", command=self.refresh)
        self.refresh_button.grid(row=0, column=2, sticky="e")
        root.bind("<F5>", lambda event: self.refresh())
        self.busy = ttk.Progressbar(bottom, mode="indeterminate", length=120)
        self.busy.grid(row=3, column=0, sticky="w", pady=6)
        self.status = tk.StringVar()
        ttk.Label(bottom, textvariable=self.status).grid(row=3, column=1, sticky="w", padx=8)
        self.cancel_button = ttk.Button(bottom, text="Cancel", command=self.cancel)
        self.cancel_button.grid(row=3, column=2, sticky="e")

        log_frame = ttk.Frame(main)
        log_frame.grid(row=2, column=0, columnspan=3, sticky="ew")
        log_frame.columnconfigure(0, weight=1)
        self.log_box = tk.Text(log_frame, height=7, state="disabled", wrap="word")
        self.log_box.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(log_frame, command=self.log_box.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.log_box.configure(yscrollcommand=scroll.set)

    # --- showing ---

    def log(self, text):
        box = self.log_box
        box.configure(state="normal")
        box.insert("end", text + "\n")
        extra = int(box.index("end-1c").split(".")[0]) - MAX_LOG_LINES
        if extra > 0:
            box.delete("1.0", "%d.0" % (extra + 1))
        box.configure(state="disabled")
        box.see("end")

    def error(self, text):
        messagebox.showerror(APP_NAME, text, parent=self.root)

    def _buttons(self):
        idle = self.job is None
        writable = idle and self.disk is not None and not self._at_partitions()
        for button, on in ((self.to_disk, writable), (self.new_folder, writable),
                           (self.delete, writable), (self.to_pc, idle and self.disk is not None),
                           (self.open_button, idle), (self.games_button, idle),
                           (self.new_button, idle),
                           (self.check_button, idle and self.disk is not None), (self.browse, idle),
                           (self.refresh_button, idle), (self.pc.up, idle), (self.hdd.up, idle),
                           (self.cancel_button, not idle)):
            button.state(["!disabled" if on else "disabled"])

    def _free(self):
        """The bytes free where files would go, or None."""
        if self.disk is None or self._at_partitions():
            return None
        try:
            return self.disk.folder(self.place).blocks_free() * 256
        except (OSError, CfsError):
            return None

    def _at_partitions(self):
        return not self.place and len(self.disk.image().partitions) > 1

    def refresh(self):
        if self.job is None:
            self.show_pc()
            self.show_disk()

    def show_pc(self):
        rows = []
        try:
            with os.scandir(self.folder) as items:
                for item in items:
                    try:
                        st, folder = item.stat(), item.is_dir()
                    except OSError:
                        continue
                    typ = "" if folder else os.path.splitext(item.name)[1][1:]
                    rows.append((item.path, item.name, typ, st.st_size, date_text(st.st_mtime),
                                 folder))
        except OSError as exc:
            self.log("Error: %s: %s" % (self.folder, exc.strerror))
        self.pc.path.set(self.folder)
        self.pc.fill(rows)
        self.pc.status.set("%d items" % len(rows))

    def show_disk(self):
        rows, hidden = [], set()
        if self.disk is None:
            self.hdd.path.set("")
            self.hdd.status.set("Open an IDE64 disk image (ide64.hdd)")
        else:
            try:
                try:
                    here = self.disk.folder(self.place)
                except FileNotFoundError:  # another program changed the disk
                    self.place = ()
                    here = self.disk.folder(())
                for e in here.entries():
                    typ = hdd_copy.disk_text(e.type_name)
                    rows.append((e.index, hdd_copy.disk_text(e.name), typ, e.size,
                                 date_text(e.mtime), e.is_dir))
                    if e.hidden:
                        hidden.add(e.index)
                self.hdd.path.set(os.path.basename(self.disk.path) + ":"
                                  + self.disk.place_text(self.place))
                self.hdd.status.set("%d items, %s free" % (
                    len(rows), human_bytes(here.blocks_free() * 256)))
            except (OSError, CfsError) as exc:
                self.disk.close()
                self.disk = None
                self.place = ()
                self.hdd.path.set("")
                self.hdd.status.set("The disk can't be read")
                self.log("Error: %s" % exc)
                rows, hidden = [], set()
        self.hdd.fill(rows, hidden)
        self._buttons()

    # --- moving about ---

    def enter_pc(self, path):
        if self.job is not None or not path:
            return
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isdir(path):
            self.error("There is no folder %s." % path)
            return
        self.folder = path
        self.show_pc()

    def up_pc(self):
        self.enter_pc(os.path.dirname(self.folder))

    def browse_pc(self):
        path = filedialog.askdirectory(parent=self.root, initialdir=self.folder)
        if path:
            self.enter_pc(path)

    def enter_disk(self, index):
        if self.job is not None or self.disk is None:
            return
        try:
            e = next((e for e in self.disk.folder(self.place).entries() if e.index == index), None)
        except (OSError, CfsError) as exc:
            self.log("Error: %s" % exc)
            e = None
        if e is not None:
            self.place += (index[1] if index[0] == "partition" else e.name,)
        self.show_disk()

    def up_disk(self):
        if self.job is None and self.place:
            self.place = self.place[:-1]
            self.show_disk()

    def browse_disk(self):
        start = os.path.dirname(self.disk.path if self.disk else self.settings["image"])
        path = filedialog.askopenfilename(
            parent=self.root, title="Open an IDE64 disk image", initialdir=start or self.folder,
            filetypes=[("IDE64 disks", "*.hdd *.img"), ("All files", "*")])
        if path:
            self.open_disk(path)

    def new_disk(self):
        """Makes an empty disk image, and opens it."""
        opened = self.disk.path if self.disk else None
        window = hdd_new.NewDiskWindow(
            self.root, os.path.dirname(opened or self.settings["image"]) or self.folder, opened)
        self.root.wait_window(window.top)
        if window.result is not None:
            self.start("Making", "make", *window.result, job_class=hdd_new.NewDiskJob,
                       done=lambda job: job.path and self.open_disk(job.path))

    def open_disk(self, path):
        try:
            disk = hdd_copy.Disk(path)
        except (OSError, CfsError) as exc:
            self.error("%s can't be opened:\n\n%s" % (path, exc))
        else:
            if self.disk is not None:
                self.disk.close()
            self.disk = disk
            self.place = ()
        self.show_disk()

    # --- jobs ---

    def start(self, verb, method, *args, job_class=hdd_copy.Job, log=None, done=None, **options):
        """Runs a Job's method in a thread; _poll shows how it goes. log gets its lines
        instead of the log below, and done the job when it has ended."""
        put = self.queue.put

        def tell(text):
            put(("log", text, log))

        def ask(name):
            answer = queue.Queue()
            put(("ask", name, answer))
            return answer.get()

        latest = {"text": ""}

        def progress(name, done):
            latest["text"] = "%s %s%s" % (verb or "Getting", name, "  (%s)" % human_bytes(done) if done else "")

        job = job_class(self.disk, log=tell, progress=progress,
                           ask=ask, plain=self.plain.get(),
                           split=hdd_copy.SPLIT_LIMIT if self.split.get() else 0,
                           song_lengths=self.song_lengths.get(), **options)

        def run():
            started = time.time()
            try:
                getattr(job, method)(*args)
            except Exception as exc:  # shown, whatever it is
                job.errors += 1
                tell("Error: %s" % hdd_copy.error_text(exc))
            put(("done", job, time.time() - started))

        self.job_done = done
        self.job, self.job_info = job, latest
        self._buttons()
        self.busy.start(20)
        threading.Thread(target=run, daemon=True).start()

    def _poll(self):
        try:
            while True:
                self._message(*self.queue.get_nowait())
        except queue.Empty:
            pass
        finally:
            self.timer = self.root.after(80, self._poll)
        if self.job is not None:
            self.status.set(self.job_info["text"])
            if self.job_done is not None and self.checker is not None and self.checker.alive():
                self.checker.status.set(self.job_info["text"][:70])
        elif self.checker is not None and self.checker.alive():
            self.checker.status.set("")

    def _message(self, kind, what, more=None):
        if kind == "log":
            (more or self.log)(what)
        elif kind == "ask":
            more.put(self.ask_replace(what))
        elif kind == "done":
            self.busy.stop()
            self.job = self.job_info = None
            if self.job_done is not None:
                self.status.set("Cancelled" if what.cancel.is_set() else "Done")
                self.refresh()
                self.job_done(what)
                return
            text = "%d files" % what.files
            if what.bytes:
                text += ", %s in %.1f s" % (human_bytes(what.bytes), more)
            if what.skipped:
                text += ", %d skipped" % what.skipped
            text += ", %d errors" % what.errors if what.errors else ""
            self.status.set("Done: " + text)
            self.log("Done: " + text)
            self.refresh()

    def ask_replace(self, name):
        """yes, no, all, none or cancel, for a file that is already there."""
        if self.job is None or self.job.cancel.is_set():
            return "cancel"
        box = tk.Toplevel(self.root)
        box.title(APP_NAME)
        box.transient(self.root)
        box.resizable(False, False)
        answer = {"value": "cancel"}

        def choose(value):
            answer["value"] = value
            box.destroy()

        ttk.Label(box, text="%s is already there. Replace it?" % name, padding=12).pack()
        row = ttk.Frame(box, padding=(12, 0, 12, 12))
        row.pack()
        for text, value in (("Replace", "yes"), ("Replace all", "all"), ("Skip", "no"),
                            ("Skip all", "none"), ("Cancel", "cancel")):
            ttk.Button(row, text=text, command=lambda v=value: choose(v)).pack(side="left", padx=2)
        box.bind("<Escape>", lambda event: choose("cancel"))
        box.grab_set()
        self.root.wait_window(box)
        return answer["value"]

    def cancel(self):
        if self.job is not None:
            self.job.cancel.set()

    def copy_in(self):
        paths = self.pc.selected()
        if not paths:
            self.error("Select files or folders on the left first.")
            return
        self.start("Copying", "copy_in", paths, self.place)

    def copy_out(self):
        indexes = self.hdd.selected()
        if not indexes:
            self.error("Select files or folders on the right first.")
            return
        self.start("Copying", "copy_out", self.place, indexes, self.folder)

    def check_disk(self):
        if self.job is None and self.disk is not None:
            self.checker = hdd_check.CheckWindow(self)

    def open_plugins(self, folder=None):
        """The plugins and function keys of the IDE64 file manager."""
        if self.plugins is not None and self.plugins.root.winfo_exists():
            self.plugins.root.lift()
            return
        top = tk.Toplevel(self.root)
        folder = folder or self.settings["plugins_folder"]
        try:
            hdd_plugins.add_bundled(folder)
            self.plugins = plugingui.Window(top, folder, hdd_plugins.PluginDisk(self), self.open_plugins)
        except OSError as exc:
            top.destroy()
            self.error("The plugin folder can't be used: %s" % exc)
            return
        self.settings["plugins_folder"] = self.plugins.project.folder

    def get_games(self):
        """Games and applications of the IDE64 Warez site, into the folder open on the right."""
        target = None
        if self.disk is not None and not self._at_partitions():
            target = self.hdd.path.get()
        window = warez_gui.GamesWindow(self.root, self.settings, target,
                                       ide64warez.is_root(self.place), self._free())
        self.root.wait_window(window.top)
        if window.result is not None:
            games, folder, copy, options = window.result
            self.start("", "run", games, folder, self.place if copy else None,
                       job_class=ide64warez.WarezJob, **options)

    def make_folder(self):
        name = simpledialog.askstring(APP_NAME, "Name of the new folder on the disk:",
                                      parent=self.root)
        if name and name.strip():
            self.start("Making", "make_folder", self.place, name.strip())

    def remove(self):
        indexes = self.hdd.selected()
        if not indexes:
            self.error("Select what to delete on the right first.")
            return
        names = [row[1] for item, row in self.hdd.rows.items() if row[0] in indexes]
        what = names[0] if len(names) == 1 else "these %d items" % len(names)
        if messagebox.askyesno(APP_NAME, "Delete %s from the disk? Folders go with everything "
                               "in them. This can't be undone." % what,
                               icon="warning", default="no", parent=self.root):
            self.start("Deleting", "remove", self.place, indexes)

    def close(self):
        if self.job is not None:
            self.error("Something is still being copied or deleted: wait, or press Cancel first.")
            return
        if self.plugins is not None and self.plugins.root.winfo_exists() \
                and not self.plugins.close():
            return
        self.settings.update(folder=self.folder, plain=self.plain.get(),
                             split=self.split.get(),
                             song_lengths=self.song_lengths.get(), geometry=self.root.geometry())
        if self.disk is not None:
            self.settings["image"] = self.disk.path
            self.disk.close()
        try:
            save_settings(self.settings_path, self.settings)
        except OSError:
            pass
        self.root.after_cancel(self.timer)
        self.root.destroy()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Copy files between this PC and an IDE64 disk "
                                 "image (.hdd).")
    ap.add_argument("image", nargs="?", help="the disk image to open")
    ap.add_argument("--settings", default=default_settings_path(), help="the settings file")
    args = ap.parse_args(argv)
    root = tk.Tk()
    App(root, os.path.abspath(args.settings), args.image)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
