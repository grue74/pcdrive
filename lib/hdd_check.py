# SPDX-License-Identifier: GPL-2.0-or-later
"""The disk check of IDE64 ImageTool: cfs_fsck.py run as a job, and the window that
shows what it finds, what a repair would do, and makes the repair."""

import os
import shutil
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import cfs_fsck
import hdd_copy
from cfs_image import CfsError

CHUNK = 4 << 20
MANY = 10  # problems of one kind shown, unless all are asked for


class CheckJob(hdd_copy.Job):
    """Checks a disk, or repairs it or a copy of it. result is the last check's Fsck
    (with findings), or None."""

    def __init__(self, disk, **options):
        hdd_copy.Job.__init__(self, disk, **options)
        self.result = None
        self.checked = None  # the file it is about

    def _tick(self, path):
        self._check()
        self.progress(path, 0)

    def _fsck(self, path):
        f = cfs_fsck.Fsck(path, tick=self._tick)
        f.run()
        self.result, self.checked = f, path
        return f

    def check(self):
        return self._run(self._fsck, self.disk.path)

    def _copy(self, target):
        source = self.disk.path
        size = os.path.getsize(source)
        if shutil.disk_usage(os.path.dirname(target)).free < size:
            raise CfsError("there is no room for a copy of the disk in %s"
                           % os.path.dirname(target))
        dst = open(target, "wb")  # not in the try: when this fails, nothing is removed
        try:
            with dst, open(source, "rb") as src:
                done = 0
                while True:
                    self._check()
                    data = src.read(CHUNK)
                    if not data:
                        break
                    dst.write(data)
                    done += len(data)
                    self.progress("the disk to %s" % os.path.basename(target), done)
        except BaseException:
            os.remove(target)
            raise

    def repair(self, target=None):
        """Repairs a copy of the disk made at target, or the disk itself (None)."""
        def work():
            if target is not None:
                self.log("Copying the disk to %s" % target)
                self._copy(target)
            path = target or self.disk.path
            # a cancel stops between rounds only: a round is made whole
            r = cfs_fsck.Repair(path, self.log, tick=self._tick)
            try:
                r.run()
            finally:
                if target is None:
                    self.disk.close()  # read again: it has changed
                self.log("%d repairs made%s" % (len(r.done), "; some could not be finished"
                                                if r.stuck else ""))
            self._fsck(path)
        return self._run(work)


def report(job, every=False, layout=False):
    """The lines of the log window for a finished check."""
    f = job.result
    lines = cfs_fsck.report_lines(job.checked, f, f.findings, every, layout)
    lines = [line.replace("(-v shows all)", "(tick \"Show every problem\")") for line in lines]
    plan = f.plan()
    bad = sum(x.level != cfs_fsck.INFO for x in f.findings)
    lines.append("")
    if plan:
        lines.append("What a repair would do:")
        shown = plan if every else plan[:MANY * 5]
        lines += ["  partition %d: %s" % (p + 1, fix.what) for p, fix in shown]
        if len(shown) < len(plan):
            lines.append("  ... and %d more" % (len(plan) - len(shown)))
    elif bad:
        lines.append("These problems can't be repaired by this tool.")
    else:
        lines.append("The disk is in order: nothing to repair.")
    return lines


class CheckWindow:
    """The log window. app is hdd_gui.App, which runs the jobs."""

    def __init__(self, app):
        self.app = app
        self.job = None  # the last finished check
        self.extra = []  # what a repair did, before the report
        self.top = top = tk.Toplevel(app.root)
        top.title("Check disk: " + os.path.basename(app.disk.path))
        top.columnconfigure(0, weight=1)
        top.rowconfigure(0, weight=1)
        box = ttk.Frame(top, padding=(8, 8, 8, 0))
        box.grid(row=0, column=0, sticky="nsew")
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.text = tk.Text(box, width=110, height=28, wrap="word", state="disabled")
        self.text.tag_configure("ERROR", foreground="#c00000")
        self.text.tag_configure("WARNING", foreground="#a06000")
        self.text.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(box, command=self.text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.text.configure(yscrollcommand=scroll.set)
        ticks = ttk.Frame(top, padding=(8, 4))
        ticks.grid(row=1, column=0, sticky="w")
        self.every = tk.BooleanVar()
        self.layout = tk.BooleanVar()
        ttk.Checkbutton(ticks, text="Show every problem, not ten of each", variable=self.every,
                        command=self.show).pack(side="left")
        ttk.Checkbutton(ticks, text="Show how files and free space lie on the disk",
                        variable=self.layout, command=self.show).pack(side="left", padx=12)
        low = ttk.Frame(top, padding=8)
        low.grid(row=2, column=0, sticky="ew")
        low.columnconfigure(0, weight=1)
        self.status = tk.StringVar()
        ttk.Label(low, textvariable=self.status).grid(row=0, column=0, sticky="w")
        self.buttons = {}
        for i, (name, text, command) in enumerate((
                ("again", "Check again", self.check),
                ("copy", "Repair a copy…", self.repair_copy),
                ("repair", "Repair this disk…", self.repair_disk),
                ("save", "Save log…", self.save),
                ("cancel", "Cancel", app.cancel),
                ("close", "Close", self.close))):
            self.buttons[name] = ttk.Button(low, text=text, command=command)
            self.buttons[name].grid(row=0, column=i + 1, padx=2)
        top.protocol("WM_DELETE_WINDOW", self.close)
        self.check()

    def alive(self):
        return bool(self.top.winfo_exists())

    def _start(self, method, *args):
        self.job, self.extra = None, []
        self.write([])
        self.app.start("Checking", method, *args, job_class=CheckJob, log=self.add,
                       done=self.finished)
        self.set_buttons()

    def check(self):
        if self.app.job is None and self.app.disk is not None:
            self._start("check")

    def set_buttons(self):
        idle = self.app.job is None
        plan = bool(idle and self.job is not None and self.job.result.plan())
        here = bool(self.job and self.app.disk and self.job.checked == self.app.disk.path)
        for name, on in (("again", idle), ("copy", plan and here), ("repair", plan and here),
                         ("save", idle), ("cancel", not idle), ("close", idle)):
            self.buttons[name].state(["!disabled" if on else "disabled"])

    def add(self, line):
        self.extra.append(line)
        self.write(self.extra)

    def finished(self, job):
        self.job = job if job.result is not None else None
        if self.alive():
            self.show()
            self.set_buttons()

    def show(self):
        if self.app.job is not None:
            return
        lines = list(self.extra)
        if self.job is not None:
            lines += ([""] if lines else []) + report(self.job, self.every.get(),
                                                      self.layout.get())
        self.write(lines)

    def write(self, lines):
        if not self.alive():
            return
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        for line in lines:
            for part in line.split("\n"):
                word = part.split(" ", 1)[0]
                self.text.insert("end", part + "\n",
                                 (word,) if word in ("ERROR", "WARNING") else ())
        self.text.configure(state="disabled")

    def repair_copy(self):
        stem, ext = os.path.splitext(self.app.disk.path)
        path = filedialog.asksaveasfilename(
            parent=self.top, title="Save the repaired copy as",
            initialdir=os.path.dirname(stem), defaultextension=ext or ".hdd",
            initialfile=os.path.basename(stem) + "-repaired" + (ext or ".hdd"))
        if not path:
            return
        path = os.path.abspath(path)
        if os.path.exists(path) and os.path.samefile(path, self.app.disk.path):
            messagebox.showerror("IDE64 ImageTool", "That is the disk itself. Give the copy "
                                 "another name.", parent=self.top)
            return
        self._start("repair", path)

    def repair_disk(self):
        if messagebox.askyesno(
                "IDE64 ImageTool", "Repair %s itself? Damaged files and folders can be cut or "
                "removed, and this can't be undone. Keep a copy of the disk first, or use "
                "\"Repair a copy\"." % os.path.basename(self.app.disk.path),
                icon="warning", default="no", parent=self.top):
            self._start("repair")

    def save(self):
        path = filedialog.asksaveasfilename(
            parent=self.top, title="Save the log", defaultextension=".txt",
            initialdir=os.path.dirname(self.app.disk.path) if self.app.disk else None,
            initialfile="disk-check.txt", filetypes=[("Text files", "*.txt")])
        if path:
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(self.text.get("1.0", "end-1c"))
            except OSError as exc:
                messagebox.showerror("IDE64 ImageTool", "The log could not be saved: %s"
                                     % exc.strerror, parent=self.top)

    def close(self):
        if self.app.job is None:
            self.top.destroy()
