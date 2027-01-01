# SPDX-License-Identifier: GPL-2.0-or-later
"""New IDE64 disk images for IDE64 ImageTool, laid out as CFSfdisk makes them, and
how much room the games, the applications and HVSC take."""

import os
import shutil
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import cfs_image
import hdd_copy
from cfs_image import SECTOR, CfsError

MB = 1 << 20
CHUNK = 8192  # sectors written at a time
FIRST = 2  # the first partition's first sector
MAX_SECTORS = 1 << 28  # an address has 28 bits
DELETED = b"%DELETED  FILES%"


def card(megabytes):
    """A little less than the card's nominal size: cards of one size differ, and the
    image must not be bigger than the card it is written to."""
    return megabytes * 1000000 * 98 // 100 // MB * MB


SIZES = [("8 MB, to try things", 8 * MB)] + [
    ("%d MB card" % n, card(n)) for n in (64, 128, 256, 512)] + [
    ("%d GB card" % n, card(n * 1000)) for n in (1, 2, 4, 8, 16, 32)]
OTHER = "Other size"
# What takes how many MB on a disk, folders and file trees included: measured on
# 2027-01-01 with everything on the IDE64 Warez site, and the whole HVSC 86.
CONTENTS = [("All games of the IDE64 Warez site", 73), ("All its applications", 8),
            ("The whole HVSC (release 86)", 389)]


def format_sectors(total, label, parts):
    """{sector: contents} of an empty disk of total sectors; all others are zeros.
    parts: [(PETSCII name, first sector, end)]."""
    address = cfs_image._lba_bytes
    out = {0: cfs_image.make_boot(total, label)}
    table = bytearray(SECTOR)
    for i, (name, start, end) in enumerate(parts):
        deleted, root = start + 2, start + 3  # after the bitmap and an unused sector
        e = i * 32
        table[e:e + 16] = name.ljust(16, b"\0")
        table[e + 0x10:e + 0x20] = address(start) + address(end) + address(deleted) + address(root)
        table[e + 0x10] |= 0x90
        table[e + 0x14] |= 0x10
        for g in range(start, end, 4096):
            free = min(4096, end - g)
            bits = bytearray(b"\xff" * (free // 8) + bytes([0xFF00 >> free % 8 & 0xFF]))[:SECTOR]
            bits[0] &= 0x0F if g == start else 0x3F
            out[g] = bytes(bits.ljust(SECTOR, b"\0"))

        def folder(name, this, attr):
            a = bytearray(name.ljust(16) + address(this) + address(root)
                          + bytes([attr]) + b"DIR" + bytes(4))
            a[0x10] |= 0x80
            a[0x14] |= 0x80
            return bytes(a)
        out[deleted] = folder(DELETED, deleted, 0x2B).ljust(SECTOR, b"\0")
        entry = bytearray(DELETED + bytes(4) + address(deleted) + b"\xabDIR" + bytes(4))
        entry[0x14] |= 0x80
        out[root] = (folder(name, root, 0x3B) + entry).ljust(SECTOR, b"\0")
    out[1] = out[total - 1] = bytes(table)
    return out


def split_disk(total, wanted):
    """[(name, start, end)] for [(name, sectors or None)]: those with None share what
    the others leave."""
    if not 1 <= len(wanted) <= 16:
        raise CfsError("a disk has 1 to 16 partitions")
    room = total - 1 - FIRST  # the last sector has the backup of the partition table
    open_ones = sum(n is None for _, n in wanted)
    rest = room - sum(n or 0 for _, n in wanted)
    if rest < 0 or open_ones and rest // open_ones < 2048:
        raise CfsError("the partitions are bigger than the disk")
    out, at = [], FIRST
    for name, n in wanted:
        if n is None:
            open_ones -= 1
            n = rest if not open_ones else rest // (open_ones + 1)
            rest -= n
        if n < 2048:
            raise CfsError("a partition needs 1 MB or more")
        out.append((name, at, at + n))
        at += n
    return out


class NewDiskJob(hdd_copy.Job):
    path = None  # the new disk, when it is ready

    def make(self, path, total, label, parts):
        try:
            self._make(path, total, format_sectors(total, label, parts))
            self.path = path
            self.log("Made %s: %d MB" % (path, total * SECTOR // MB))
        except hdd_copy.Cancelled:
            self.log("Cancelled.")

    def _make(self, path, total, sectors):
        if shutil.disk_usage(os.path.dirname(path)).free < total * SECTOR:
            raise CfsError("there is no room for it in %s" % os.path.dirname(path))
        part = path + ".part"  # an older file goes when the new one is complete
        f = open(part, "wb")
        try:
            with f:
                places = sorted(sectors, reverse=True)
                for at in range(0, total, CHUNK):
                    self._check()
                    data = bytearray(min(CHUNK, total - at) * SECTOR)
                    while places and places[-1] < at + CHUNK:
                        n = places.pop()
                        data[(n - at) * SECTOR:(n - at + 1) * SECTOR] = sectors[n]
                    f.write(data)
                    self.progress(os.path.basename(path), at * SECTOR + len(data))
            cfs_image.Image(part).close()
            os.replace(part, path)
        except BaseException:
            os.remove(part)
            raise


class NewDiskWindow:
    """Modal. result: None, or the arguments for NewDiskJob.make."""

    ROWS = 4

    def __init__(self, parent, folder, open_path):
        self.result, self.folder, self.open_path = None, folder, open_path
        self.top = top = tk.Toplevel(parent)
        top.title("New IDE64 disk")
        top.transient(parent)
        top.resizable(False, False)
        box = ttk.Frame(top, padding=10)
        box.pack(fill="both", expand=True)

        line = ttk.Frame(box)
        line.pack(fill="x")
        ttk.Label(line, text="Size:").pack(side="left")
        self.size = tk.StringVar(value="1 GB card")
        choice = ttk.Combobox(line, textvariable=self.size, state="readonly", width=22,
                              values=[name for name, _ in SIZES] + [OTHER])
        choice.pack(side="left", padx=6)
        self.other = tk.StringVar()
        self.other_entry = ttk.Entry(line, textvariable=self.other, width=8)
        self.other_entry.pack(side="left")
        ttk.Label(line, text="MB").pack(side="left", padx=(4, 16))
        ttk.Label(line, text="Disk name:").pack(side="left")
        self.label = tk.StringVar(value="ide64")
        ttk.Entry(line, textvariable=self.label, width=18).pack(side="left", padx=6)

        group = ttk.LabelFrame(box, text="Partitions", padding=8)
        group.pack(fill="x", pady=10)
        ttk.Label(group, text="Name").grid(row=0, column=1, sticky="w")
        ttk.Label(group, text="MB (empty: the rest)").grid(row=0, column=2, sticky="w")
        self.parts = []
        for i in range(self.ROWS):
            name, size = tk.StringVar(value="" if i else "main"), tk.StringVar()
            ttk.Label(group, text="%d" % (i + 1)).grid(row=i + 1, column=0, padx=(0, 8))
            ttk.Entry(group, textvariable=name, width=20).grid(row=i + 1, column=1, pady=2)
            ttk.Entry(group, textvariable=size, width=10).grid(row=i + 1, column=2, padx=8,
                                                               sticky="w")
            self.parts.append((name, size))
        ttk.Label(group, text="Leave the names empty that you don't need. Plugins and BOOT go on "
                              "partition 1.").grid(row=self.ROWS + 1, column=0, columnspan=3,
                                                   sticky="w", pady=(6, 0))

        group = ttk.LabelFrame(box, text="What fits on it?", padding=8)
        group.pack(fill="x")
        self.contents = []
        for name, size in CONTENTS:
            on = tk.BooleanVar(value=True)
            ttk.Checkbutton(group, variable=on, text="%s: about %d MB" % (name, size)).pack(
                anchor="w")
            self.contents.append((on, size))
            on.trace_add("write", lambda *args: self.show())
        self.fits = ttk.Label(group, justify="left", wraplength=520)
        self.fits.pack(anchor="w", pady=(6, 0))
        ttk.Label(group, text="Only an estimate: nothing is copied now.").pack(anchor="w")

        low = ttk.Frame(box)
        low.pack(fill="x", pady=(10, 0))
        self.message = ttk.Label(low, foreground="#c00000", wraplength=360, justify="left")
        self.message.pack(side="left")
        ttk.Button(low, text="Close", command=top.destroy).pack(side="right")
        self.button = ttk.Button(low, text="Make the disk…", command=self.make)
        self.button.pack(side="right", padx=6)
        for variable in [self.size, self.other, self.label] + [v for p in self.parts for v in p]:
            variable.trace_add("write", lambda *args: self.show())
        top.bind("<Escape>", lambda event: top.destroy())
        self.show()
        top.grab_set()

    def sectors(self):
        size = dict(SIZES).get(self.size.get())
        if size is None:
            size = self.megabytes(self.other.get(), "the disk") * MB
        if not 4 * MB <= size <= MAX_SECTORS * SECTOR:
            raise CfsError("a disk can have 4 to %d MB" % (MAX_SECTORS * SECTOR // MB))
        return size // SECTOR

    @staticmethod
    def megabytes(text, what):
        text = text.strip()
        if not (text.isascii() and text.isdigit()):
            raise CfsError("give the size of %s in MB, as a whole number" % what)
        return int(text)

    def arguments(self):
        """(sectors, disk name, partitions); CfsError says what is wrong."""
        total = self.sectors()
        wanted = []
        for name, size in self.parts:
            if name.get().strip():
                wanted.append((hdd_copy.disk_name(name.get().strip(), folder=True)[0],
                               self.megabytes(size.get(), name.get().strip()) * MB // SECTOR
                               if size.get().strip() else None))
        label = self.label.get().strip()
        return (total, hdd_copy.disk_name(label, folder=True)[0] if label else b"",
                split_disk(total, wanted))

    def show(self):
        self.other_entry.state(["!disabled" if self.size.get() == OTHER else "disabled"])
        try:
            self.arguments()
            problem = ""
        except CfsError as exc:
            problem = str(exc)
        self.message.configure(text=problem)
        self.button.state(["disabled" if problem else "!disabled"])
        need = sum(size for on, size in self.contents if on.get())
        text = "Together about %d MB." % need
        if need:
            enough = next(name for name, size in SIZES if size >= need * MB * 105 // 100)
            text += " The smallest size that holds them: %s." % enough
            try:
                spare = self.sectors() * SECTOR // MB - need
                text += "\nThe chosen size has room for them, and %d MB to spare." % spare \
                    if spare >= 0 else "\nThe chosen size is %d MB too small for them." % -spare
            except CfsError:
                pass
        self.fits.configure(text=text)

    def make(self):
        arguments = self.arguments()
        path = filedialog.asksaveasfilename(
            parent=self.top, title="Save the new disk as", initialdir=self.folder,
            initialfile="ide64.hdd", defaultextension=".hdd",
            filetypes=[("IDE64 disks", "*.hdd *.img"), ("All files", "*")])
        if not path:
            return
        path = os.path.abspath(path)
        if self.open_path and os.path.exists(path) and os.path.samefile(path, self.open_path):
            messagebox.showerror("New disk", "That disk is open now. Choose another name.",
                                 parent=self.top)
            return
        self.result = (path,) + arguments
        self.top.destroy()
