# SPDX-License-Identifier: GPL-2.0-or-later
"""The plugins of the IDE64 file manager, in IDE64 ImageTool: puts what plugincore.py
makes (MAN,USR, the PLUGINS folder, BOOT) onto the open disk. plugingui.py and
keysgui.py are the windows; PluginDisk is how they reach the disk."""

import io
import os
import shutil
import time
from tkinter import messagebox

import cfs_image
import hdd_copy
import ide64warez
import plugincore as core
import pclink
from cfs_image import CfsError, CfsWriteError

# plugin releases that aren't on the download site
BUNDLED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bundled")
LAST = (b"MAN", b"BOOT")  # written when all the plugins are on the disk


def add_bundled(folder):
    """Puts the bundled releases into a plugin folder that is new."""
    plugins = os.path.join(folder, "plugins")
    if not os.path.exists(plugins):
        os.makedirs(plugins)
        for name in os.listdir(BUNDLED):
            shutil.copyfile(os.path.join(BUNDLED, name), os.path.join(plugins, name))


def system_place(image):
    """The place of partition 1's root, where IDEDOS looks for MAN,USR and BOOT."""
    if not any(p.number == 0 for p in image.partitions):
        raise CfsError("the disk has no partition 1, where the plugins go")
    return (0,) if len(image.partitions) > 1 else ()


class PluginJob(hdd_copy.Job):
    """Puts files {"plugins/sid,prg": data} into the root of partition 1. What they
    replace is saved first, into a new folder in backups (a PC folder)."""

    replaced = same = 0
    saved = None  # the folder with what was replaced

    def put(self, files, backups):
        return self._run(self._put, files, backups)

    def _old(self, folder, cname, ftype):
        """The files the new one replaces: also one without a type, which IDEDOS
        could start instead of the new PRG."""
        types = (ftype, b"") if ftype == b"PRG" else (ftype,)
        found = (hdd_copy.find(folder, cname, t) for t in types)
        return [e for e in found if e is not None]

    def _put(self, files, backups):
        root = self.disk.folder(system_place(self.disk.image()))
        folders, todo, need = {(): root}, [], 0
        for name in sorted(files):  # a folder comes before what is in it
            *above, last = name.split("/")
            parts = tuple(hdd_copy.disk_name(p, folder=True)[0] for p in above)
            for k in range(1, len(parts) + 1):
                if parts[:k] not in folders:
                    up = folders[parts[:k - 1]]
                    e = up and hdd_copy.find(up, parts[k - 1], b"DIR")
                    folders[parts[:k]] = hdd_copy.sub_folder(up, e) if e else None
            cname, ftype = ide64warez.zip_member_name(last)
            todo.append((name, parts, cname, ftype, files[name]))
            need += hdd_copy.sectors_needed(len(files[name]))
        if need > root.image.blocks_free(root.partition):
            raise CfsWriteError(28, "plugins")
        # look at everything before the first change
        work, save = [], []
        for name, parts, cname, ftype, data in todo:
            self._check()
            folder = folders[parts]
            old = self._old(folder, cname, ftype) if folder else []
            contents = [folder.open(e.index).read_all() for e in old]
            if len(old) == 1 and old[0].type_name == ftype and contents[0] == data:
                self.same += 1
                continue
            for e, was in zip(old, contents):
                if not (e.writeable and e.deleteable):
                    raise CfsError("%s is locked on the disk: nothing was changed" % name)
                save.append((parts, hdd_copy.pc_name(e.name, e.type_name), was))
            work.append((name, parts, cname, ftype, data))
        if save:
            self._save(save, backups)
        self._always = "all"
        work.sort(key=lambda w: not w[1] and w[2] in LAST)
        for name, parts, cname, ftype, data in work:
            for k in range(1, len(parts) + 1):
                if folders[parts[:k]] is None:
                    folders[parts[:k]] = folders[parts[:k - 1]].mkdir(parts[k - 1])
            folder = folders[parts]
            self._store(name, cname, ftype, len(data), time.time(), lambda d=data: io.BytesIO(d),
                        folder)
            for e in self._old(folder, cname, ftype):
                if e.type_name != ftype:
                    folder.delete(e.index)
        self.replaced = len(save)
        self.log("Put %d files on the disk%s%s" % (
            self.files, ", %d were the same already" % self.same if self.same else "",
            "; the %d files they replaced are in %s" % (self.replaced, self.saved)
            if save else ""))

    def _save(self, save, backups):
        """Keeps what is going to be replaced. Raises OSError when it can't."""
        base = os.path.join(backups, time.strftime("%Y-%m-%d %H.%M.%S"))
        self.saved, n = base, 1
        while os.path.exists(self.saved):
            n += 1
            self.saved = "%s (%d)" % (base, n)
        for parts, name, data in save:
            folder = os.path.join(self.saved, *(hdd_copy.pc_name(p, None) for p in parts))
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, name), "xb") as f:
                f.write(data)


class PluginDisk:
    """What the plugin windows need from the main window (hdd_gui.App)."""

    def __init__(self, app):
        self.app = app

    def problem(self):
        if self.app.disk is None:
            return "No disk is open. Open one in the main window first."
        if self.app.job is not None:
            return "The main window is still busy with the disk. Wait for it, or cancel it there."
        try:
            system_place(self.app.disk.image())
        except (CfsError, OSError) as exc:
            return hdd_copy.error_text(exc)
        return None

    def put(self, files, folder, parent):
        """Asks, and puts files on the disk. folder: the plugin project's."""
        problem = self.problem()
        if problem:
            messagebox.showerror("Put on the disk", problem, parent=parent)
            return
        backups = os.path.join(folder, "replaced")
        what = [text for name, text in (("man,usr", "the file manager's config (MAN,USR)"),
                                        ("boot,prg", "the function keys (BOOT)")) if name in files]
        count = sum(name.startswith("plugins/") for name in files)
        if count:
            what.append("%d files for the PLUGINS folder" % count)
        if not messagebox.askokcancel(
                "Put on the disk", "This puts %s onto partition 1 of %s.\n\nFiles there with the "
                "same names are replaced. They are saved first, in\n%s" % (
                    " and ".join(", ".join(what).rsplit(", ", 1)),
                    os.path.basename(self.app.disk.path), backups), parent=parent):
            return

        def done(job):
            if not parent.winfo_exists():
                return
            if job.errors or job.cancel.is_set():
                messagebox.showerror("Put on the disk", "It was not completed: see the log in the "
                                     "main window.", parent=parent)
            else:
                messagebox.showinfo("Put on the disk", "Done: %d files written, %d were the same "
                                    "already.%s" % (job.files, job.same, "\n\nStart the file manager "
                                                    "with MAN! the first time." if "man,usr" in files
                                                    else ""), parent=parent)

        self.app.start("Writing", "put", files, backups, job_class=PluginJob, done=done)

    def boot(self):
        """The BOOT program of the disk, or None."""
        disk = self.app.disk
        with disk.lock:
            try:
                folder = disk.folder(system_place(disk.image()))
                e = hdd_copy.find(folder, b"BOOT", b"PRG") or hdd_copy.find(folder, b"BOOT", b"")
                return folder.open(e.index).read_all() if e is not None else None
            finally:
                disk.release()
