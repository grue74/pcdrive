#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Checks an IDE64 CFS 0.11 disk image (ide64.hdd, a copy of a CF card) for damage,
and repairs it on request.

A check only reads: the image is opened for reading and nothing is written. It
walks every partition, folder (hidden ones and the deleted files too), file tree
and link, and checks what it finds against the usage bitmaps:

- ERROR: damage that loses data or will: a sector two things use (cross-linked),
  a used sector the bitmap calls free (the next save overwrites it), an address
  outside its partition, a folder chain that loops, a free bit past the end of
  a partition, a partition table that doesn't fit the disk.
- WARNING: things that are wrong but harmless so far: lost sectors (marked used,
  used by nothing), sectors past the end of a file (IDEDOS's CFSfsck calls it
  "filelength too short"), a file never closed, a folder label that names the
  wrong sector, two entries with the same name, a name with * ? : = , in it.
- INFO: unusual but valid: files with holes (no sector for a block of zeros;
  they read as zeros), long folders, odd dates, a partition table whose
  backup differs.

The rules are those of the CFS 0.11 description and fusecfs 2.0.4 (see
cfs_image.py): each 4096-sector group of a partition has a bitmap sector, a 1
bit is a free sector, bit b is byte b >> 3, mask 128 >> (b & 7), and the first
two sectors of a group (the bitmap and the one beside it) are never handed out.

--repair writes a repaired copy (NAME-repaired.hdd beside the image, or -o);
the image itself is changed only with --in-place. It mends what IDEDOS's own
CFSfsck mends, in rounds, checking the disk again after each:

1. Sectors in use that the bitmap calls free are marked used, and free bits
   past a partition's end are cleared (before anything is allocated).
2. The structure: a sector two things use is copied for the second one (a
   folder keeps its sector; a file gets the copy, so it reads as before); a
   folder chain that loops is cut where it turns back; an address outside the
   partition is cleared (a hole in a file, the end of a folder chain, or the
   entry removed when it is the entry's own); a folder reached from two
   entries keeps the entry its label names; a file never closed and an entry
   of unknown type are removed (as CFSfsck does), unless the entry leads to a
   folder whose label names this folder: then it is made a folder again; a
   label naming the wrong sectors is corrected; a file with a size but no
   data gets size 0.
3. Sectors past the end of a file are freed (the file reads as before).
4. Lost sectors are freed, but only after a check that found the structure
   whole: a broken walk could call sectors lost that an entry still uses.

Not repaired (reported): names with bad characters or twice in a folder, a
missing folder label, partition table errors, a missing $CF record, an image
file shorter than its disk, an entry with no name, a link with no target.

--optimize writes a copy that saves fast (NAME-optimized.hdd, or -o; the image
itself only with --in-place). IDEDOS looks for free space from the group of
the folder it saves into onwards, reading the bitmap of each full group on
the way (about 16 ms each; -l says how many per folder), so a disk whose
folders sit in full groups, with the free space at the end, is slow to save
to. The optimizer keeps the last sectors of every group free: whole files with
data there are moved into free space lower down in groups that have room, in
one piece. Folders, entries and tree nodes stay where they are. Only a disk
that checks clean is optimized (repair it first).

    python cfs_fsck.py ide64.hdd            report problems
    python cfs_fsck.py -v ide64.hdd         every problem, not ten of each kind
    python cfs_fsck.py -l ide64.hdd         also the layout: files in pieces,
                                            folder sectors, free space runs, and
                                            how far a save searches for space
    python cfs_fsck.py --repair ide64.hdd   repair into ide64-repaired.hdd
    python cfs_fsck.py --repair -o fixed.hdd ide64.hdd
    python cfs_fsck.py --repair --in-place ide64.hdd
    python cfs_fsck.py --optimize ide64.hdd saving made fast, into
                                            ide64-optimized.hdd (-o, --in-place)

Needs Python 3.4 or later and cfs_image.py beside it; on an 8 GB card with
178,000 files a check takes about 20 s and 60 MB of memory.

Exit status: 0 clean (INFO only), 1 problems found (after --repair: problems
left), 2 not a CFS disk / unreadable / the output file exists.
"""

import argparse
import array
import errno
import os
import re
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cfs_image  # noqa: E402
from cfs_image import FTYPE_DEL, FTYPE_DIR, FTYPE_FILE, FTYPE_LNK, FTYPE_REL, SECTOR  # noqa: E402

ERROR, WARNING, INFO = "ERROR", "WARNING", "INFO"
GROUP = 4096
DATA_FROM = 128  # data sectors from here in a group; below it folders and tree nodes
MAX_TREE_LEVEL = 7  # 8**6 * 64 KB is past 4 GB, the largest size a file can have
MAX_FOLDER_DEPTH = 200
BAD_NAME = set(b"*?:=,")       # not in a name (is_valid_name_type in fusecfs)
BAD_TYPE = set(b"*?:=,<> ")    # not in a type
FOLDER_SECTORS_FUSECFS = 64  # fusecfs won't grow a folder past this
REPAIR_ROUNDS = 12
SEARCH_MS = 16  # IDEDOS 0.91 reads a full bitmap sector in a save's search (cfs_bench)
SLOW_SEARCH = 30  # that many full bitmap sectors: about half a second
SPREAD_MAX = 512  # --optimize: free data sectors kept at the end of each group, at most

# Who keeps a sector two things use: the bitmap's sectors, then a folder, then a
# tree node; the others get a copy (data, tree nodes) or lose the pointer (folders).
KEEPS = {"system": 3, "folder": 2, "tree": 1, "data": 0, "link": 0}
# While one of these is found, the walk may have missed sectors in use: lost
# sectors are not freed.
WALK_INCOMPLETE = {"loop", "cross-linked", "outside", "address", "deep", "tree",
                   "folder-twice", "entry", "unclosed"}


def show(name):
    """A PETSCII name for the report: shifted letters as capitals, the rest hex."""
    out = []
    for b in name:
        if 0x20 <= b < 0x7F:
            out.append(chr(b))
        elif 0xC1 <= b <= 0xDA:
            out.append(chr(b - 0x80))
        elif b == 0xA0:
            out.append(" ")
        else:
            out.append("{%02X}" % b)
    return "".join(out)


def rev3(n):
    return ((n & 1) << 2) | (n & 2) | ((n >> 2) & 1)


def first_chunk(level):
    """The number of the first 64 KB chunk held at a tree level."""
    return (8 ** level - 1) // 7


def ranges(sectors):
    """'5, 7-9, ...' for a sorted list of sector numbers (the first eight runs)."""
    runs = []
    for n in sectors:
        if runs and runs[-1][1] == n - 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    shown = ", ".join("%d" % a if a == b else "%d-%d" % (a, b) for a, b in runs[:8])
    return shown + (", ..." if len(runs) > 8 else "")


class Finding:
    def __init__(self, level, kind, message, partition=None):
        self.level, self.kind, self.message, self.partition = level, kind, message, partition

    def __str__(self):
        where = "partition %d: " % (self.partition + 1) if self.partition is not None else ""
        return "%-7s %s%s" % (self.level, where, self.message)


class Fix:
    """One repair. stage: "bitmap", "structure", "truncate" or "lost" (the order they
    are made in); op and args say what to write (Repair.apply); what is for people.

    A pointer's place (ref) is one of:
      ("entry", sector, offset)   the address at $14 of a folder entry
      ("chain", sector)           a folder sector's next sector (slices at $14)
      ("slot", node, i)           data sector i of a tree node
      ("child", node, d)          child d of a tree node (slices at d * 64)"""

    def __init__(self, stage, op, args, what):
        self.stage, self.op, self.args, self.what = stage, op, args, what

    @property
    def key(self):
        return (self.op, self.args)


class Disk(cfs_image.Image):
    """The image, read through one open handle; geometry only, no partition checks.
    writable: opened for the optimizer's writes too (write_run)."""

    def __init__(self, path, writable=False):
        self.path = path
        self.skew, self.boot = cfs_image.disk_layout(path)  # a partition copy: skew 1
        self.size = os.path.getsize(path) + self.skew * SECTOR
        self.cache = {}
        self._fh = open(path, "r+b" if writable else "rb")
        try:
            self._geometry()
        except BaseException:
            self._fh.close()
            raise

    def _geometry(self):
        boot = self.sector(0)
        if boot[8:24] != cfs_image.SIGNATURE:
            raise cfs_image.CfsError("not a CFS 0.11 disk (no signature at byte 8)")
        g = boot[4:8]
        self.heads = (g[0] & 0x4F) + 1
        self.cylinders = (g[1] << 8) + g[2]
        self.sectors = g[3]
        self.lba = bool(self.heads & 0x40)
        if self.lba:  # the number of sectors (16384 on an 8 MB disk)
            self.total = self.address(g)
        else:  # the highest head, cylinder and sector (CHS disks: none seen yet)
            if self.heads == 0 or self.sectors == 0:
                raise cfs_image.CfsError("bad disk geometry in sector 0")
            self.total = (self.cylinders + 1) * self.heads * self.sectors

    def close(self):
        self._fh.close()

    def sector(self, n):
        if n < self.skew:
            return self.boot
        data = self.cache.get(n)
        if data is not None:
            return data
        self._fh.seek((n - self.skew) * SECTOR)
        data = self._fh.read(SECTOR).ljust(SECTOR, b"\0")
        if len(self.cache) >= 4096:
            self.cache.clear()
        self.cache[n] = data
        return data

    def present(self, n):
        return (n + 1) * SECTOR <= self.size

    def read_run(self, n, count):
        """count sectors from n on, as stored (not through the cache)."""
        self._fh.seek((n - self.skew) * SECTOR)
        return self._fh.read(count * SECTOR).ljust(count * SECTOR, b"\0")

    def write_run(self, n, data):
        """Writes whole sectors from n on (a Disk opened writable)."""
        if len(data) % SECTOR or n < self.skew or n * SECTOR + len(data) > self.size:
            raise cfs_image.CfsWriteError(errno.EIO, "sector %d" % n)
        self._fh.seek((n - self.skew) * SECTOR)
        self._fh.write(data)
        for k in range(n, n + len(data) // SECTOR):
            self.cache.pop(k, None)

    def flush(self):
        self._fh.flush()


class PartitionCheck:
    """One CFS partition: walk, claim, compare with the bitmaps."""

    def __init__(self, fsck, number, raw):
        self.fsck = fsck
        self.disk = fsck.disk
        self.number = number
        self.raw = raw
        self.name = cfs_image.text(raw[:16])
        d = self.disk
        self.start = d.address(raw[0x10:0x14])
        self.end = d.address(raw[0x14:0x18])
        self.deldir = d.address(raw[0x18:0x1C])
        self.root = d.address(raw[0x1C:0x20])
        self.bam = self.start + (raw[0x1C] >> 7)
        self.seen = None
        self.owners = None  # second pass: sector -> [(what, pointer's place, role)]
        self.findings = []
        self.fixes = {}  # Fix.key -> Fix, in the order found
        self.lost = []  # lost sector numbers
        self.files = self.folders = self.data = 0
        self.free_bits = 0
        # the layout (--layout): how files, folders and free space lie on the disk
        self.one_piece = self.in_pieces = self.pieces = 0
        self.most_pieces = (0, "")
        self.folder_sectors = self.folder_needed = self.folder_entries = 0
        self.free_runs = self.largest_free = self.full_groups = self.groups = 0
        self.first_free_group = None  # the number of the first group with a free sector
        self.save_near = []  # (folder path, the sector a save into it searches from)
        self.data_free = []  # per group: the last free data position (128-4095), or -1
        # for the optimizer: (path, tree root, data sectors in file order) per file
        self.collect = [] if fsck.collect else None

    # --- reporting -------------------------------------------------------------------

    def report(self, level, kind, message):
        if self.owners is None:  # the second pass only names owners
            self.findings.append(Finding(level, kind, message, self.number))

    def fix(self, stage, op, args, what):
        if self.owners is None:
            f = Fix(stage, op, args, what)
            self.fixes.setdefault(f.key, f)

    def fix_pointer(self, ref, what, why):
        """A pointer that can't be kept: cleared, or its entry removed when it is
        the entry's own (a file, folder or link with nowhere to go)."""
        if ref is None:
            return
        if ref[0] == "entry":
            self.fix("structure", "remove", ref[1:], "removed the entry of %s: %s" % (what, why))
        elif ref[0] == "slot":
            self.fix("structure", "clear", ref, "%s: a hole where %s" % (what, why))
        elif ref[0] == "child":
            self.fix("structure", "clear", ref, "%s: cut where %s" % (what, why))
        else:
            self.fix("structure", "clear", ref, "%s: ended where %s" % (what, why))

    # --- addresses and claims ----------------------------------------------------------

    def pointer(self, b, what, ref=None):
        """The sector an address names, or None; a bad one is reported (and, with
        the place it is in, cleared by a repair)."""
        if not ((b[0] & 0x4F) | b[1] | b[2] | b[3]):
            return None
        if self.disk.lba and not b[0] & 0x40:
            self.report(ERROR, "address", "%s: address %s is not an LBA address" % (what, b.hex()))
            self.fix_pointer(ref, what, "address %s is not an LBA address" % b.hex())
            return None
        n = self.disk.address(b)
        if n is None:
            self.report(ERROR, "address", "%s: address %s is not on the disk" % (what, b.hex()))
            self.fix_pointer(ref, what, "address %s is not on the disk" % b.hex())
            return None
        if not self.start <= n < self.end:
            self.report(ERROR, "outside", "%s: sector %d is outside the partition (%d-%d)"
                        % (what, n, self.start, self.end - 1))
            self.fix_pointer(ref, what, "sector %d is outside the partition" % n)
            return None
        if not self.disk.present(n):
            self.report(ERROR, "missing", "%s: sector %d is past the end of the image file"
                        % (what, n))
        return n

    def claim(self, n, what, ref=None, role="system"):
        """Marks sector n as used by what (through the pointer at ref; role: what the
        sector is to it); False when it was already used."""
        i = n - self.start
        if self.owners is not None:
            if n in self.owners:
                self.owners[n].append((what, ref, role))
            return True
        s = self.seen[i]
        if s < 2:
            self.seen[i] = s + 1
        return s == 0

    # --- the walk ----------------------------------------------------------------------

    def run(self):
        size = self.end - self.start
        self.seen = bytearray(size)
        self.walk()
        crossed, marked_free = self.compare_bitmaps()
        if crossed or marked_free:
            self.owners = {n: [] for n in crossed + marked_free}
            self.walk()
            for n in crossed:
                self.findings.append(Finding(ERROR, "cross-linked", "sector %d is used by %s"
                                             % (n, " and by ".join(w for w, _, _ in self.owners[n])),
                                             self.number))
                self.plan_cross_link(n, self.owners[n])
            for n in marked_free:
                self.findings.append(Finding(ERROR, "marked-free",
                                             "sector %d is used by %s but marked free: the "
                                             "next save can overwrite it"
                                             % (n, " and ".join(w for w, _, _ in self.owners[n])),
                                             self.number))
            if marked_free:
                f = Fix("bitmap", "use", tuple(marked_free),
                        "marked %d sectors used that are in use (%s)"
                        % (len(marked_free), ranges(marked_free)))
                self.fixes[f.key] = f
        self.seen = None

    def plan_cross_link(self, n, owners):
        """The owner that matters most keeps sector n; a file or tree that used it
        too gets a copy, a folder chain that ran into it is cut there."""
        keeper = max(range(len(owners)), key=lambda i: (KEEPS[owners[i][2]], -i))
        for i, (what, ref, role) in enumerate(owners):
            if i == keeper or ref is None:
                continue
            if role in ("data", "link", "tree"):
                f = Fix("structure", "clone", (n, ref, role),
                        "copied sector %d for %s (%s keeps it)" % (n, what, owners[keeper][0]))
            elif ref[0] == "entry":
                f = Fix("structure", "remove", ref[1:],
                        "removed the entry of %s (sector %d is %s's)" % (what, n, owners[keeper][0]))
            else:
                f = Fix("structure", "clear", ref,
                        "cut %s before sector %d (%s's)" % (what, n, owners[keeper][0]))
            self.fixes.setdefault(f.key, f)

    def walk(self):
        self.folder_paths = {}
        self.folder_refs = {}  # first sector -> (the entry's place, parent, name)
        for g in range(self.start, self.end, GROUP):
            for n in (g, g + 1):
                if n < self.end:
                    self.claim(n, "the partition's bitmap" if n == self.bam + (g - self.start)
                               else "the sector beside the bitmap")
        self.deldir_reached = False
        self.folder(self.root, "/", self.root, 0, "root")
        if self.deldir is not None and self.deldir not in self.folder_paths:
            self.report(INFO, "deleted-folder", "no entry in the root folder leads to the "
                        "deleted files folder (sector %d)" % self.deldir)
            self.folder(self.deldir, "/(deleted files)", self.root, 1, "deleted")

    def folder(self, first, path, parent, depth, role, ref=None, name=None):
        if first in self.folder_paths:
            if not (first == self.deldir and self.folder_paths[first] != "/"):
                self.report(ERROR, "folder-twice", "folder %s is the same folder as %s"
                            % (path, self.folder_paths[first]))
                self.plan_folder_twice(first, path, ref, parent, name)
            return
        self.fsck.tick(path)
        self.folder_paths[first] = path
        self.folder_refs[first] = (ref, parent, name)
        self.folders += 1
        if depth > MAX_FOLDER_DEPTH:
            self.report(ERROR, "deep", "folder %s is more than %d folders deep" % (path, depth))
            return
        names = {}
        chain = set()
        n, count, used, prev = first, 0, 0, None
        near = None
        while n is not None:
            if n in chain:
                self.report(ERROR, "loop", "folder %s: its sector chain loops back to sector %d"
                            % (path, n))
                self.fix("structure", "clear", ("chain", prev),
                         "cut the chain of folder %s where it loops back" % path)
                break
            chain.add(n)
            if not self.claim(n, "folder %s" % path, ref if prev is None else ("chain", prev),
                              "folder") and self.owners is None:
                break  # cross-linked; reported with both owners later, don't follow it
            data = self.disk.sector(n)
            if count == 0:
                self.label(data, first, parent, path, role)
            for off in range(32 if count == 0 else 0, SECTOR, 32):
                if data[off + 0x18] & 0x80:
                    used += 1
                elif near is None:
                    near = n
                self.entry(data[off:off + 32], path, first, names, depth, (n, off))
            count += 1
            prev = n
            n = self.pointer(cfs_image._slices(data, 0x14, 32), "folder %s, sector %d's next sector"
                             % (path, n), ("chain", n))
        if self.owners is None:
            if role != "deleted" and prev is not None:
                self.save_near.append((path, near if near is not None else prev))
            self.folder_sectors += count
            self.folder_entries += used
            self.folder_needed += (used + 1 + 15) // 16  # the label too
        if count > FOLDER_SECTORS_FUSECFS:
            self.report(INFO, "long-folder", "folder %s has %d sectors (fusecfs stops at %d)"
                        % (path, count, FOLDER_SECTORS_FUSECFS))
        for (name, typ), k in names.items():
            if k > 1:
                self.report(WARNING, "same-name", "folder %s has %d entries called %s,%s"
                            % (path, k, show(name), show(typ)))

    def plan_folder_twice(self, first, path, ref, parent, name):
        """Two entries lead to one folder: the one its label names (parent and
        name) keeps it, the other is removed; on a tie, the first one found."""
        old_ref, old_parent, old_name = self.folder_refs[first]
        label = self.disk.sector(first)
        is_label = label[0x18] & 7 == FTYPE_DIR and not label[0x18] & 0x80
        label_parent = self.disk.address(label[0x14:0x18]) if is_label else None
        label_name = cfs_image.text(label[:16]).rstrip(b" ")

        def score(p, nm):
            return (p == label_parent) + (nm is not None and nm == label_name)
        if old_ref is not None and score(parent, name) > score(old_parent, old_name):
            self.fix("structure", "remove", old_ref[1:], "removed the entry of folder %s (the "
                     "folder's label names %s)" % (self.folder_paths[first], path))
        elif ref is not None:
            self.fix("structure", "remove", ref[1:], "removed the entry of folder %s (it is "
                     "folder %s)" % (path, self.folder_paths[first]))

    def label(self, data, first, parent, path, role):
        attr = data[0x18]
        if attr & 7 != FTYPE_DIR or attr & 0x80:
            self.report(WARNING, "no-label", "folder %s: the first entry is not the folder's "
                        "label (attributes %02X)" % (path, attr))
            return
        this = self.disk.address(data[0x10:0x14])
        up = self.disk.address(data[0x14:0x18])
        if this != first:
            self.report(WARNING, "label", "folder %s: its label names sector %s, not %d"
                        % (path, this, first))
        if up != parent:
            self.report(WARNING, "label", "folder %s: its label names sector %s as the parent, "
                        "not %d" % (path, up, parent))
        if this != first or up != parent:
            self.fix("structure", "label", (first, parent),
                     "corrected the label of folder %s" % path)

    def leads_to_subfolder(self, raw, folder_first):
        """Whether an entry's address names a folder whose label names folder_first
        as its parent: then the entry was a folder's."""
        b = raw[0x14:0x18]
        if not (b[0] & 0x4F) | b[1] | b[2] | b[3] or (self.disk.lba and not b[0] & 0x40):
            return False
        n = self.disk.address(b)
        if n is None or not self.start <= n < self.end or not self.disk.present(n):
            return False
        label = self.disk.sector(n)
        return (label[0x18] & 7 == FTYPE_DIR and not label[0x18] & 0x80
                and self.disk.address(label[0x10:0x14]) == n
                and self.disk.address(label[0x14:0x18]) == folder_first)

    def entry(self, raw, path, folder_first, names, depth, at):
        attr = raw[0x18]
        ftype = attr & 7
        name = cfs_image.text(raw[:16])
        here = (path.rstrip("/") + "/" + show(name)) if name else path + "(no name)"
        own = ("entry",) + at  # the place of the entry's address
        if not attr & 0x80:
            if not ftype:
                return  # a free entry: not closed, type 0 (as deleting leaves it)
            # not closed but with a type: a file being written when the machine
            # stopped. Its sectors are taken, so they are claimed here (not "lost");
            # IDEDOS's own CFSfsck removes such files, and so does a repair.
            typ = show(cfs_image.text(raw[0x19:0x1C]))
            self.report(WARNING, "unclosed", "%s,%s was never closed (being written when the "
                        "machine stopped?)" % (here, typ))
            self.fix("structure", "remove", at, "removed %s,%s, never closed" % (here, typ))
            if ftype in (FTYPE_FILE, FTYPE_REL):
                size = int.from_bytes(raw[0x10:0x13], "little")
                if ftype == FTYPE_FILE:
                    size |= raw[0x13] << 24
                self.tree(self.pointer(raw[0x14:0x18], here), size, here, own, quiet=True)
            elif ftype == FTYPE_LNK:
                n = self.pointer(raw[0x14:0x18], here)
                if n is not None:
                    self.claim(n, "link %s" % here, own, "link")
            return
        if ftype > FTYPE_LNK or ftype == FTYPE_DEL:
            # a closed entry is a file, REL file, folder or link; type 0 ("DEL") is
            # only for free entries (no real disk has a closed one, and IDEDOS's
            # CFSfsck calls it an unknown filetype)
            self.report(ERROR, "entry", "%s: unknown entry type %d" % (here, ftype))
            if self.leads_to_subfolder(raw, folder_first):
                self.fix("structure", "dir", at, "made %s a folder again (its type was %d; "
                         "it leads to a folder that names this one)" % (here, ftype))
            else:
                self.fix("structure", "remove", at, "removed %s, of unknown type %d"
                         % (here, ftype))
            return
        if not name:
            self.report(WARNING, "no-name", "%s: an entry with no name" % here)
        typ = cfs_image.text(raw[0x19:0x1C])
        if set(name) & BAD_NAME or (ftype != FTYPE_DIR and set(typ) & BAD_TYPE):
            self.report(WARNING, "name", "%s,%s: a character a name or type can't have"
                        % (here, show(typ)))
        key = (name, b"DIR" if ftype == FTYPE_DIR else typ)
        names[key] = names.get(key, 0) + 1  # a name may be there once per type
        t = raw[0x1C:0x20]
        if any(t) and cfs_image.decode_time(t) is None:
            self.report(INFO, "date", "%s: the date %s is not a date" % (here, t.hex()))
        hidden = bool(raw[0x14] & 0x80)
        if ftype == FTYPE_DIR:
            sub = self.pointer(raw[0x14:0x18], here, own)
            if sub is None:
                self.report(ERROR, "entry", "%s: a folder entry that leads nowhere" % here)
                self.fix("structure", "remove", at, "removed the entry of %s, a folder entry "
                         "that leads nowhere" % here)
                return
            if hidden and sub == self.deldir:
                self.deldir_reached = True
            self.folder(sub, here + "/", folder_first, depth + 1,
                        "deleted" if sub == self.deldir else "folder", own, name)
        elif ftype in (FTYPE_FILE, FTYPE_REL):
            self.files += 1
            if ftype == FTYPE_REL:
                size = raw[0x10] | raw[0x11] << 8 | raw[0x12] << 16
                if not raw[0x13]:
                    self.report(WARNING, "rel-record", "%s: a REL file with record length 0"
                                % here)
            else:
                size = int.from_bytes(raw[0x10:0x14], "little")
            root = self.pointer(raw[0x14:0x18], here, own)
            if root is None and size and not ((raw[0x14] & 0x4F) | raw[0x15] | raw[0x16]
                                             | raw[0x17]):
                self.fix("structure", "size", at + (ftype, 0),
                         "set the size of %s to 0: it has no data" % here)
            self.tree(root, size, here, own)
        elif ftype == FTYPE_LNK:
            self.files += 1
            n = self.pointer(raw[0x14:0x18], here, own)
            if n is None:
                self.report(WARNING, "link-target", "%s: a link with no target sector" % here)
            else:
                self.claim(n, "link %s" % here, own, "link")

    def after(self, n):
        """The data sector that follows n in one piece. Data goes in sectors 128-4095 of
        a group: 0-1 are the bitmap's, 2-127 are kept for folders and tree nodes
        (find_free_sector in fusecfs, and what IDEDOS does on real disks), so after
        sector 4095 of a group a file goes on at sector 128 of the next."""
        n += 1
        if (n - self.start) % GROUP == 0:
            n += DATA_FROM
        return n

    def tree(self, root, size, here, own=None, quiet=False):
        """Claims a file's tree and data; own: the place of the entry's address;
        quiet: no findings about its size (an unclosed file's size isn't final)."""
        expected = (size + SECTOR - 1) // SECTOR
        if root is None:
            if size:
                self.report(ERROR, "tree", "%s: %d bytes but no data" % (here, size))
            return
        present = past_end = 0
        nodes = set()
        placed = []  # (sector of the file, sector on the disk)
        stack = [(root, 0, 0, own)]
        while stack:
            node, level, m, ref = stack.pop()
            if node in nodes:
                self.report(ERROR, "tree", "%s: its data tree loops back to sector %d" % (here, node))
                self.fix("structure", "clear", ref, "cut the data tree of %s where it loops "
                         "back" % here)
                continue
            nodes.add(node)
            if not self.claim(node, "%s (tree)" % here, ref, "tree") and self.owners is None:
                continue
            data = self.disk.sector(node)
            base = (first_chunk(level) + m) * 128
            for i in range(128):
                b = data[i * 4:i * 4 + 4]
                if (b[0] & 0x4F) | b[1] | b[2] | b[3]:
                    n = self.pointer(b, here, ("slot", node, i))
                    if n is None:
                        continue
                    self.claim(n, here, ("slot", node, i), "data")
                    self.data += 1
                    placed.append((base + i, n))
                    if base + i < expected:
                        present += 1
                    else:
                        past_end += 1
            for slot in range(8):
                link = cfs_image._slices(data, slot * 64, 4)
                child = self.pointer(link, "%s (tree)" % here, ("child", node, slot))
                if child is None:
                    continue
                if level + 1 > MAX_TREE_LEVEL:
                    self.report(ERROR, "tree", "%s: its data tree is deeper than a file can be"
                                % here)
                    self.fix("structure", "clear", ("child", node, slot),
                             "cut the data tree of %s below the deepest level" % here)
                    continue
                stack.append((child, level + 1, m * 8 + rev3(slot), ("child", node, slot)))
        if placed and self.owners is None:
            placed.sort()
            pieces = 1 + sum(1 for (_, a), (_, b) in zip(placed, placed[1:])
                             if b != self.after(a))
            self.pieces += pieces
            if pieces == 1:
                self.one_piece += 1
            else:
                self.in_pieces += 1
                self.most_pieces = max(self.most_pieces, (pieces, here))
            if self.collect is not None and not quiet:
                self.collect.append((here, root, array.array("I", (n for _, n in placed))))
        if quiet:
            return
        if past_end:
            self.report(WARNING, "past-end", "%s: %d sectors past the end of the file (%d bytes); "
                        "lost space" % (here, past_end, size))
            self.fix("truncate", "truncate", (root, expected),
                     "freed %d sectors past the end of %s" % (past_end, here))
        if present < expected:
            self.report(INFO, "holes", "%s: %d of its %d sectors have no data sector (holes, "
                        "they read as zeros)" % (here, expected - present, expected))

    # --- the bitmaps -------------------------------------------------------------------

    def compare_bitmaps(self):
        crossed, marked_free = [], []
        lost = self.lost
        ones = bytes.maketrans(b"\x00\x01\x02", b"011")
        for g in range(self.start, self.end, GROUP):
            k = (g - self.start) // GROUP
            bm_sector = self.bam + k * GROUP
            if not self.disk.present(bm_sector):
                self.report(ERROR, "bitmap", "the bitmap of sectors %d-%d (sector %d) is past the "
                            "end of the image file" % (g, min(g + GROUP, self.end) - 1, bm_sector))
                continue
            free = int.from_bytes(self.disk.sector(bm_sector), "big")
            seen = self.seen[g - self.start:g - self.start + GROUP]
            count = len(seen)
            used = int(seen.translate(ones).decode() or "0", 2) << (GROUP - count)
            inside = ((1 << count) - 1) << (GROUP - count)
            judged = inside & ~(3 << (GROUP - 2))  # the first two of a group: not judged
            beyond = free & ~inside
            if beyond:
                self.report(ERROR, "past-partition", "the bitmap marks %d sectors past the "
                            "partition's end as free; a save could write outside the partition"
                            % bin(beyond).count("1"))
                self.fix("bitmap", "past-partition", (bm_sector, count),
                         "marked the %d sectors past the partition's end used"
                         % bin(beyond).count("1"))
            self.free_bits += bin(free & judged).count("1")
            if self.owners is None:
                f = free & judged
                data_bits = f & ((1 << (GROUP - DATA_FROM)) - 1)  # positions 128-4095
                # the last free position: its bit is the lowest one set
                self.data_free.append(GROUP - (data_bits & -data_bits).bit_length()
                                      if data_bits else -1)
                self.groups += 1
                if not f:
                    self.full_groups += 1
                else:
                    if self.first_free_group is None:
                        self.first_free_group = self.groups - 1
                    self.free_runs += bin(f & ~(f >> 1)).count("1")
                    self.largest_free = max(self.largest_free,
                                            max(map(len, format(f, "0%db" % GROUP).split("0"))))
            bad = used & free & judged
            gone = ~used & ~free & judged
            for bits, out in ((bad, marked_free), (gone, lost)):
                while bits:
                    top = bits.bit_length() - 1
                    out.append(g + (GROUP - 1 - top))
                    bits &= ~(1 << top)
            twice = seen.find(2)
            while twice >= 0:
                crossed.append(g + twice)
                twice = seen.find(2, twice + 1)
        if lost:
            self.report(WARNING, "lost", "%d sectors are marked used but nothing uses them "
                        "(%s)" % (len(lost), ranges(lost)))
        return crossed, marked_free

    # --- repairs -----------------------------------------------------------------------

    def plan(self):
        """This round's repairs: the bitmap ones always (they make allocating
        safe); then the structure ones, or when there are none the truncations,
        or when there are none of those either the lost sectors, and those only
        if the walk was whole."""
        fixes = list(self.fixes.values())
        bitmap = [f for f in fixes if f.stage == "bitmap"]
        for stage in ("structure", "truncate"):
            now = [f for f in fixes if f.stage == stage]
            if now:
                # copies first: they allocate, and nothing is freed before them
                now.sort(key=lambda f: f.op != "clone")
                return bitmap + now
        if self.lost and not any(x.kind in WALK_INCOMPLETE for x in self.findings):
            return bitmap + [Fix("lost", "free", tuple(self.lost), "freed %d lost sectors (%s)"
                                 % (len(self.lost), ranges(self.lost)))]
        return bitmap


class Fsck:
    def __init__(self, path, collect=False, tick=None):
        """collect: also list every file's data sectors (PartitionCheck.collect),
        for the optimizer; some 40 MB on an 8 GB disk. tick(path): called for each
        folder; it can stop the check with an exception."""
        self.path = path
        self.tick = tick or (lambda path: None)
        self.collect = collect
        self.disk = Disk(path)
        self.findings = []
        self.partitions = []

    def report(self, level, kind, message):
        self.findings.append(Finding(level, kind, message))

    def run(self):
        try:
            return self._run()
        finally:
            self.disk.close()

    def _run(self):
        d = self.disk
        if d.size < d.total * SECTOR:
            self.report(WARNING if d.lba else INFO, "short", "the image file has %d sectors, the disk %d: the rest "
                        "reads as zeros" % (d.size // SECTOR, d.total))
        elif d.size > d.total * SECTOR:
            self.report(INFO, "long", "the image file is %d sectors longer than the disk"
                        % (d.size // SECTOR - d.total))
        boot = d.sector(0)
        if boot[0x1FE:0x200] != b"\x55\xaa" or not any(
                boot[at + 4] == 0xCF for at in range(0x1BE, 0x1FE, 16)):
            self.report(WARNING, "no-cf-partition", "sector 0 has no PC partition record of type "
                        "$CF: IDEDOS reads such a disk but won't save to it")
        tables = []
        for at in (0x18, 0x1C):
            n = d.address(boot[at:at + 4])
            if n is None or not d.present(n):
                self.report(ERROR, "table", "the %s partition table (sector %s) can't be read"
                            % ("main" if at == 0x18 else "backup", n))
                tables.append((n, None))
            else:
                tables.append((n, d.sector(n)))
        (main_at, main), (backup_at, backup) = tables
        if main is None and backup is None:
            raise cfs_image.CfsError("neither partition table can be read")
        if main is not None and backup is not None and main != backup:
            diff = [i // 32 + 1 for i in range(0, SECTOR, 32) if main[i:i + 32] != backup[i:i + 32]]
            self.report(INFO, "table", "the backup partition table differs from the main one "
                        "(entries %s)" % ", ".join(map(str, diff)))
        table = main if main is not None else backup
        spans = []
        for i in range(16):
            e = table[i * 32:(i + 1) * 32]
            if not e[0x10] & 0x80:
                continue
            start, end = d.address(e[0x10:0x14]), d.address(e[0x14:0x18])
            if start is None or end is None or not start < end:
                self.report(ERROR, "table", "partition %d: bad start or end" % (i + 1))
                continue
            if end > d.total:
                self.report(ERROR, "table", "partition %d ends at sector %d, past the disk's end "
                            "(%d)" % (i + 1, end, d.total))
                continue
            for other, (s2, e2) in spans:
                if start < e2 and s2 < end:
                    self.report(ERROR, "table", "partitions %d and %d overlap" % (other + 1, i + 1))
            for t in (0, main_at, backup_at):
                if t is not None and start <= t < end:
                    self.report(ERROR, "table", "partition %d covers sector %d, which holds a "
                                "partition table" % (i + 1, t))
            spans.append((i, (start, end)))
            if (e[0x14] & 0xB0) != 0x10:
                continue  # not CFS (GEOS, ...): not checked
            p = PartitionCheck(self, i, e)
            for what, n in (("root folder", p.root), ("deleted files folder", p.deldir)):
                if n is None or not start <= n < end:
                    self.report(ERROR, "table", "partition %d: its %s is not inside it" % (i + 1, what))
                    p = None
                    break
            if p is not None:
                self.partitions.append(p)
        for p in self.partitions:
            p.run()
            self.findings.extend(p.findings)
        return self.findings

    def plan(self):
        """[(partition number, Fix)] for this round."""
        return [(p.number, f) for p in self.partitions for f in p.plan()]


# --- repairing ------------------------------------------------------------------------


class Repair:
    """Makes the repairs Fsck plans, in rounds, on the image file at path (which is
    changed: make a copy first, as main() does)."""

    def __init__(self, path, log=None, tick=None):
        self.path = path
        self.log = log or (lambda line: None)
        self.tick = tick  # for the checks between the rounds (Fsck)
        self.done = []  # (round, partition number, Fix)
        self.findings = None
        self.stuck = False  # a round planned what the one before had made

    def run(self, rounds=REPAIR_ROUNDS):
        """Repairs until a check plans nothing; returns that check's findings."""
        previous = None
        for number in range(1, rounds + 1):
            f = Fsck(self.path, tick=self.tick)
            self.findings = f.run()
            plan = f.plan()
            if not plan:
                return self.findings
            keys = [(p, fix.key) for p, fix in plan]
            if keys == previous:
                self.stuck = True
                return self.findings
            previous = keys
            image = cfs_image.Image(self.path)
            try:
                parts = {p.number: p for p in image.partitions}
                for p, fix in plan:
                    if p in parts:
                        self.apply(image, parts[p], fix)
                        self.done.append((number, p, fix))
                        self.log("round %d, partition %d: %s" % (number, p + 1, fix.what))
                image.flush()
            finally:
                image.close()
        f = Fsck(self.path, tick=self.tick)
        self.findings = f.run()
        self.stuck = bool(f.plan())
        return self.findings

    # --- the writes ------------------------------------------------------------------

    @staticmethod
    def set_pointer(image, ref, n):
        """Writes sector n's address (None: no sector) at a pointer's place."""
        kind, sector = ref[0], ref[1]
        raw = bytearray(image.sector(sector))
        address = image.offset_to(n) if n is not None else None
        if kind == "entry":
            image.insert_address(raw, ref[2] + 0x14, n)
        elif kind == "chain":
            cfs_image._set_slices(raw, 0x14, 32, address)
        elif kind == "slot":
            image.insert_address(raw, ref[2] * 4, n)
        elif kind == "child":
            cfs_image._set_slices(raw, ref[2] * 64, 4, address)
        else:
            raise ValueError(kind)
        image.write_sector(sector, raw)

    @staticmethod
    def set_bit(image, partition, n, free):
        bitmap, b = image._bitmap_of(partition, n)
        raw = bytearray(image.sector(bitmap))
        if free:
            raw[b >> 3] |= 0x80 >> (b & 7)
        else:
            raw[b >> 3] &= ~(0x80 >> (b & 7)) & 0xFF
        image.write_sector(bitmap, raw)

    def apply(self, image, partition, fix):
        op, args = fix.op, fix.args
        if op == "use":
            for n in args:
                self.set_bit(image, partition, n, False)
        elif op == "past-partition":
            bitmap, count = args
            raw = bytearray(image.sector(bitmap))
            for b in range(count, GROUP):
                raw[b >> 3] &= ~(0x80 >> (b & 7)) & 0xFF
            image.write_sector(bitmap, raw)
        elif op == "free":
            for n in args:
                image.free_sector(partition, n)
        elif op == "clone":
            n, ref, role = args
            try:
                new = image.allocate(partition, n, role != "tree")
            except cfs_image.CfsWriteError as exc:
                if exc.errno != errno.ENOSPC:
                    raise
                # no room for a copy: the second user loses the sector instead
                if ref[0] == "entry":
                    self.remove_entry(image, ref[1:])
                else:
                    self.set_pointer(image, ref, None)
                fix.what += " (no free sector for the copy: cut instead)"
                return
            image.write_sector(new, image.sector(n))  # the copy before the pointer
            self.set_pointer(image, ref, new)
        elif op == "clear":
            self.set_pointer(image, args, None)
        elif op == "remove":
            self.remove_entry(image, args)
        elif op == "dir":
            sector, off = args
            raw = bytearray(image.sector(sector))
            raw[off + 0x18] = (raw[off + 0x18] & 0xF8) | FTYPE_DIR
            raw[off + 0x19:off + 0x1C] = b"DIR"
            image.write_sector(sector, raw)
        elif op == "label":
            first, parent = args
            raw = bytearray(image.sector(first))
            image.insert_address(raw, 0x10, first)
            image.insert_address(raw, 0x14, parent)
            image.write_sector(first, raw)
        elif op == "size":
            sector, off, ftype, size = args
            raw = bytearray(image.sector(sector))
            if ftype == FTYPE_REL:  # $13 is the record length
                raw[off + 0x10:off + 0x13] = size.to_bytes(3, "little")
            else:
                raw[off + 0x10:off + 0x14] = size.to_bytes(4, "little")
            image.write_sector(sector, raw)
        elif op == "truncate":
            root, keep = args
            cfs_image.WriteFile.free_tree(image, partition, root, 0, keep,
                                          max(1, (keep + 127) // 128), set())
        else:
            raise ValueError(op)

    @staticmethod
    def remove_entry(image, at):
        """Frees an entry as delete_entry() does (not closed, type 0); the sectors
        it used are lost now, and freed in a later round."""
        sector, off = at
        raw = bytearray(image.sector(sector))
        raw[off + 0x18] &= 0x78
        image.write_sector(sector, raw)


class NotClean(Exception):
    """The disk has errors or warnings: it is not optimized."""


def tree_slots(disk, root):
    """Where a file's tree names each of its data sectors: {sector: (node, slot)}."""
    out = {}
    seen = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        raw = disk.sector(node)
        for i in range(128):
            b = raw[i * 4:i * 4 + 4]
            if (b[0] & 0x4F) | b[1] | b[2] | b[3]:  # bits 5-4 are a child link's
                out[disk.address(b)] = (node, i)
        for slot in range(8):
            link = cfs_image._slices(raw, slot * 64, 4)
            if (link[0] & 0x4F) | link[1] | link[2] | link[3]:
                stack.append(disk.address(link))
    return out


class Optimizer:
    """--optimize: makes saving fast on a disk whose folders sit in full groups.

    IDEDOS looks for a free data sector from the group of the folder it saves
    into onwards, reading each full group's bitmap on the way (search_lengths).
    Here the last `spread` data sectors of every group are made free: whole
    files with data there are moved into free space lower down (from position
    128 up to the group's own last `spread`) in groups that have room, the
    first run long enough for the whole file, so it stays in one piece; a file
    longer than every run goes in pieces. spread is half the partition's free
    data space shared out over its groups, at most SPREAD_MAX; folders get
    theirs first.

    Only file data moves: folders, entries, tree nodes and links stay where
    they are. In batches: the new sectors are marked used, the data copied as
    stored, the tree slots changed (insert_address keeps the child links in
    bits 5-4), and only then the old sectors freed. Stopped at any point, the
    disk loses nothing; it can be left with lost sectors, which --repair frees.

    The image at path is changed: make a copy first, as main() does."""

    BATCH = 1 << 15  # sectors moved per batch
    COPY_RUN = 2048  # sectors copied with one read and one write, at most

    def __init__(self, path, log=None, verbose=False, spread_max=SPREAD_MAX):
        self.path = path
        self.log = log or (lambda line: None)
        self.verbose = verbose
        self.spread_max = spread_max
        self.results = []  # a dict per CFS partition (partition())
        self.moved = []  # (partition number, file path, old sectors, new sectors)

    def run(self):
        f = Fsck(self.path, collect=True)
        findings = f.run()
        bad = [x for x in findings if x.level in (ERROR, WARNING)]
        if bad:
            raise NotClean(bad)
        disk = Disk(self.path, writable=True)
        try:
            for p in f.partitions:
                self.results.append(self.partition(disk, p))
                p.collect = None
            disk.flush()
        finally:
            disk.close()
        return self.results

    def partition(self, disk, p):
        result = {"partition": p.number, "spread": 0, "files": 0, "sectors": 0, "pieces": 0,
                  "left": 0, "skipped": None}
        if not p.raw[0x10] & 0x10:
            result["skipped"] = "write protected"
            return result
        start, end = p.start, p.end
        count = (end - start + GROUP - 1) // GROUP
        sizes = [min(GROUP, end - start - k * GROUP) for k in range(count)]
        bitmaps = [bytearray(disk.sector(p.bam + k * GROUP)) for k in range(count)]
        bits = [format(int.from_bytes(bm, "big"), "0%db" % GROUP) for bm in bitmaps]
        data_groups = [k for k in range(count) if sizes[k] > DATA_FROM]
        if not data_groups:
            return result
        free_data = sum(bits[k][DATA_FROM:sizes[k]].count("1") for k in data_groups)
        spread = min(free_data // (2 * len(data_groups)), self.spread_max)
        result["spread"] = spread
        if not spread:
            return result
        tail = [max(DATA_FROM, size - spread) for size in sizes]  # where a group's last part starts
        # the files with data in a group's last part
        in_tail = {}
        for i, (_, _, sectors) in enumerate(p.collect):
            for n in sectors:
                k, b = divmod(n - start, GROUP)
                if b >= tail[k]:
                    in_tail.setdefault(k, set()).add(i)
        if not in_tail:
            return result
        # the free space they can go to: below the last parts, in disk order
        runs = []
        for k in data_groups:
            for m in re.finditer("1+", bits[k][DATA_FROM:tail[k]]):
                runs.append([start + k * GROUP + DATA_FROM + m.start(), m.end() - m.start()])
        bits = None
        folder_groups = {(n - start) // GROUP for _, n in p.save_near}
        done = set()
        batch, size = [], 0
        for k in sorted(in_tail, key=lambda k: (k not in folder_groups, k)):
            for i in sorted(in_tail[k]):
                if i in done:
                    continue
                done.add(i)
                path, root, old = p.collect[i]
                new = self.take(runs, len(old))
                if new is None:
                    result["left"] += 1
                    continue
                batch.append((path, root, old, new))
                size += len(old)
                if size >= self.BATCH:
                    self.apply(disk, p, bitmaps, batch, result)
                    batch, size = [], 0
                    runs[:] = [r for r in runs if r[1]]
        if batch:
            self.apply(disk, p, bitmaps, batch, result)
        return result

    @staticmethod
    def take(runs, count):
        """count free sectors from runs (taken out of them): from the first run
        long enough, else from the first runs on (pieces); None if too few."""
        for r in runs:
            if r[1] >= count:
                first = r[0]
                r[0] += count
                r[1] -= count
                return list(range(first, first + count))
        if sum(r[1] for r in runs) < count:
            return None
        out = []
        for r in runs:
            n = min(r[1], count - len(out))
            out.extend(range(r[0], r[0] + n))
            r[0] += n
            r[1] -= n
            if len(out) == count:
                break
        return out

    def apply(self, disk, p, bitmaps, batch, result):
        """Moves a batch of files: [(path, tree root, old sectors, new sectors)]."""
        # every old sector must be named by its file's tree, once, before anything is written
        slots = []
        for path, root, old, new in batch:
            where = tree_slots(disk, root)
            if any(n not in where for n in old):
                raise cfs_image.CfsError("%s: its tree doesn't name the sectors the check "
                                         "found; nothing of it moved" % path)
            slots.append(where)
        # 1. the new sectors marked used
        self.write_bits(disk, p, bitmaps, (n for _, _, _, new in batch for n in new), False)
        # 2. the data copied, as stored (interleaved)
        pairs = sorted((o, n) for _, _, old, new in batch for o, n in zip(old, new))
        i = 0
        while i < len(pairs):
            o, n = pairs[i]
            j = i + 1
            while (j < len(pairs) and j - i < self.COPY_RUN and pairs[j][0] == o + (j - i)
                   and pairs[j][1] == n + (j - i)):
                j += 1
            disk.write_run(n, disk.read_run(o, j - i))
            i = j
        disk.flush()
        # 3. the trees name the new sectors
        for (path, root, old, new), where in zip(batch, slots):
            nodes = {}
            for o, n in zip(old, new):
                node, slot = where[o]
                raw = nodes.get(node)
                if raw is None:
                    raw = nodes[node] = bytearray(disk.sector(node))
                disk.insert_address(raw, slot * 4, n)
            for node, raw in nodes.items():
                disk.write_run(node, bytes(raw))
            pieces = any(b != a + 1 for a, b in zip(new, new[1:]))
            result["files"] += 1
            result["sectors"] += len(old)
            result["pieces"] += pieces
            self.moved.append((p.number, path, old, new))
            if self.verbose:
                self.log("partition %d: moved %s (%d sectors, %d-%d%s)" % (
                    p.number + 1, path, len(old), new[0], new[-1], ", in pieces" if pieces else ""))
        disk.flush()
        # 4. the old sectors freed
        self.write_bits(disk, p, bitmaps, (o for _, _, old, _ in batch for o in old), True)
        disk.flush()

    @staticmethod
    def write_bits(disk, p, bitmaps, sectors, free):
        """Marks sectors free or used in the bitmaps (kept in memory) and writes the
        bitmap sectors that changed."""
        dirty = set()
        for n in sectors:
            k, b = divmod(n - p.start, GROUP)
            if free:
                bitmaps[k][b >> 3] |= 0x80 >> (b & 7)
            else:
                bitmaps[k][b >> 3] &= ~(0x80 >> (b & 7)) & 0xFF
            dirty.add(k)
        for k in sorted(dirty):
            disk.write_run(p.bam + k * GROUP, bytes(bitmaps[k]))


def search_summary(lengths):
    """'half of them N or fewer, the most M' for search_lengths()."""
    known = sorted(c for c, _ in lengths if c is not None)
    if not known:
        return "no free space after any folder" if lengths else "no folders"
    return "half of the folders %d or fewer, the most %d" % (known[(len(known) - 1) // 2],
                                                              known[-1])


def search_lengths(p):
    """For each folder, how many full bitmap sectors a save into it reads before its
    search for a free data sector finds one: [(count, folder path)], or None for a
    folder whose forward search finds nothing (it turns back).

    IDEDOS 0.91, measured in VICE (cfs_bench): a save looks for a free data sector
    (group positions 128-4095) from the folder's sector on, in that group and then
    the next ones, reading each group's bitmap sector, about 16 ms for each full one.
    It remembers only its last search, so after a CD into another folder the cost
    comes back.
    """
    nxt = [None] * (len(p.data_free) + 1)  # the first group from k on with free data space
    for k in range(len(p.data_free) - 1, -1, -1):
        nxt[k] = k if p.data_free[k] >= 0 else nxt[k + 1]
    out = []
    for path, n in p.save_near:
        k, pos = divmod(n - p.start, GROUP)
        if not 0 <= k < len(p.data_free):
            continue
        if p.data_free[k] >= max(DATA_FROM, pos):
            out.append((0, path))  # free space after the folder's sector, in its group
            continue
        found = nxt[k + 1]
        out.append((None if found is None else found - k, path))
    return out


def layout(p):
    """What --layout prints for a partition."""
    lines = []
    files = p.one_piece + p.in_pieces
    line = "  files: %d of %d in one piece" % (p.one_piece, files)
    if p.in_pieces:
        line += ", %d in %d pieces (the most: %s, %d)" % (
            p.in_pieces, p.pieces - p.one_piece, p.most_pieces[1], p.most_pieces[0])
    lines.append(line)
    lines.append("  folders: %d entries in %d sectors; %d sectors would hold them"
                 % (p.folder_entries, p.folder_sectors, p.folder_needed))
    lines.append("  free space: %d sectors in %d runs, the longest %d; %d of %d groups of "
                 "4096 sectors have none free" % (p.free_bits, p.free_runs, p.largest_free,
                                                  p.full_groups, p.groups))
    if p.first_free_group:
        lines.append("    a search for a free sector from the start of the partition reads %d "
                     "full bitmap sectors first" % p.first_free_group)
    lengths = search_lengths(p)
    if lengths:
        known = sorted(c for c, _ in lengths if c is not None)
        lines.append("  saving: full bitmap sectors a save's search reads before it finds free "
                     "space, about %d ms each:" % SEARCH_MS)
        line = "    %d folders" % len(lengths)
        if known:
            worst = max((c, path) for c, path in lengths if c is not None)
            line += ", half of them %d or fewer, the most %d (%s)" % (
                known[(len(known) - 1) // 2], worst[0], worst[1])
        lines.append(line)
        slow = sum(1 for c, _ in lengths if c is not None and c >= SLOW_SEARCH)
        if slow:
            lines.append("    %d folders read %d or more (%.1f s or more)"
                         % (slow, SLOW_SEARCH, SLOW_SEARCH * SEARCH_MS / 1000))
        behind = sum(1 for c, _ in lengths if c is None)
        if behind:
            lines.append("    %d folders have no free space after them: the search goes back "
                         "to the groups before" % behind)
    return "\n".join(lines)


def report_lines(path, f, findings, every=False, with_layout=False):
    """The report of a check, as lines. every: all problems, not ten of each kind."""
    d = f.disk
    # no boot sector: the file starts with the partition table, and its addresses
    # count from one sector before the file (the card from its sector 1 on)
    lines = ["%s: CFS 0.11, %s, %d sectors (%.1f MB)%s" % (
        path, "LBA" if d.lba else "CHS", d.total, d.total * SECTOR / 1e6,
        ", no boot sector" if d.skew else "")]
    for p in f.partitions:
        lines.append("partition %d %r: sectors %d-%d, %d folders, %d files, %d data sectors, "
                     "%d sectors free"
                     % (p.number + 1, show(p.name), p.start, p.end - 1, p.folders, p.files, p.data,
                        p.free_bits))
        if with_layout:
            lines.append(layout(p))
    shown = {}
    for x in findings:
        key = (x.partition, x.kind)
        shown[key] = shown.get(key, 0) + 1
        if every or shown[key] <= 10:
            lines.append(str(x))
        elif shown[key] == 11:
            lines.append("        ... more of these (-v shows all)")
    counts = {lv: sum(1 for x in findings if x.level == lv) for lv in (ERROR, WARNING, INFO)}
    lines.append("%d errors, %d warnings, %d notes"
                 % (counts[ERROR], counts[WARNING], counts[INFO]))
    return lines


def print_report(path, f, findings, args):
    print("\n".join(report_lines(path, f, findings, args.verbose, args.layout)))
    return 1 if any(x.level in (ERROR, WARNING) for x in findings) else 0


def repaired_name(path, what="repaired"):
    stem, ext = os.path.splitext(path)
    return stem + "-" + what + (ext or ".hdd")


def copy_image(source, target):
    """Copies the image for a repair or an optimization; False (said why) when it can't."""
    print("copying %s to %s" % (source, target))
    try:
        with open(source, "rb") as src, open(target, "xb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
    except OSError as exc:
        print("%s: %s" % (target, exc.strerror or exc))
        return False
    return True


def optimize(args, f, findings):
    """--optimize, after the check f found findings."""
    if any(x.level in (ERROR, WARNING) for x in findings):
        print_report(args.image, f, findings, args)
        print("not optimized: the disk has problems; repair it first (--repair) and optimize "
              "the repaired copy")
        return 1
    before = {p.number: search_lengths(p) for p in f.partitions}
    target = args.image
    if not args.in_place:
        target = args.output or repaired_name(args.image, "optimized")
        if os.path.exists(target):
            print("%s exists: remove it or name another with -o" % target)
            return 2
        if not copy_image(args.image, target):
            return 2
    try:
        o = Optimizer(target, print, args.verbose)
        results = o.run()
    except NotClean:
        print("%s: the copy doesn't check clean: not optimized" % target)
        return 1
    except (OSError, cfs_image.CfsError) as exc:
        print("%s: %s" % (target, exc))
        return 2
    f = Fsck(target)
    findings = f.run()
    after = {p.number: search_lengths(p) for p in f.partitions}
    for r in results:
        n = r["partition"]
        if r["skipped"]:
            print("partition %d: %s, left as it is" % (n + 1, r["skipped"]))
            continue
        if not r["spread"]:
            print("partition %d: no free space to share out" % (n + 1))
            continue
        line = "partition %d: the last %d data sectors of each group kept free: " % (
            n + 1, r["spread"])
        if r["files"]:
            line += "moved %d files, %d sectors (%.1f MB)" % (r["files"], r["sectors"],
                                                            r["sectors"] * SECTOR / 1e6)
            if r["pieces"]:
                line += "; %d of them are in pieces now" % r["pieces"]
        else:
            line += "nothing to move"
        print(line)
        if r["left"]:
            print("  %d files could not be moved: no room for them" % r["left"])
        print("  full bitmap sectors a save's search reads: before, %s; now, %s"
              % (search_summary(before.get(n, [])), search_summary(after.get(n, []))))
    return print_report(target, f, findings, args)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Check an IDE64 CFS disk image, and repair it "
                                 "on request (into a copy unless --in-place).")
    ap.add_argument("image")
    ap.add_argument("-v", "--verbose", action="store_true", help="every problem, not ten of each")
    ap.add_argument("-l", "--layout", action="store_true",
                    help="also how files, folders and free space lie on the disk, and "
                         "how far IDEDOS searches for free space when saving")
    ap.add_argument("--repair", "--fix", action="store_true",
                    help="repair what can be repaired, into a copy (IMAGE-repaired.hdd)")
    ap.add_argument("--optimize", action="store_true",
                    help="make saving fast: free space at the end of every group, files "
                         "moved, into a copy (IMAGE-optimized.hdd)")
    ap.add_argument("-o", "--output",
                    help="with --repair or --optimize: the copy to write (must not exist)")
    ap.add_argument("--in-place", action="store_true",
                    help="with --repair or --optimize: change the image itself (keep a copy "
                         "first)")
    args = ap.parse_args(argv)
    if (args.output or args.in_place) and not (args.repair or args.optimize):
        ap.error("-o and --in-place go with --repair or --optimize")
    if args.output and args.in_place:
        ap.error("-o or --in-place, not both")
    if args.repair and args.optimize:
        ap.error("--repair or --optimize, not both: repair first, then optimize the copy")
    try:
        f = Fsck(args.image)
        findings = f.run()
    except (OSError, cfs_image.CfsError) as exc:
        print("%s: %s" % (args.image, exc))
        return 2
    if args.optimize:
        return optimize(args, f, findings)
    if not args.repair:
        return print_report(args.image, f, findings, args)
    if not f.plan():
        status = print_report(args.image, f, findings, args)
        print("nothing to repair%s" % (": the problems above are not repaired by this tool"
                                       if status else ""))
        return status
    target = args.image
    if not args.in_place:
        target = args.output or repaired_name(args.image)
        if os.path.exists(target):
            print("%s exists: remove it or name another with -o" % target)
            return 2
        if not copy_image(args.image, target):
            return 2
    try:
        r = Repair(target, print)
        findings = r.run()
    except (OSError, cfs_image.CfsError) as exc:
        print("%s: %s" % (target, exc))
        return 2
    print("%d repairs in %d rounds%s" % (len(r.done), max((n for n, _, _ in r.done), default=0),
                                         "; some could not be finished" if r.stuck else ""))
    f = Fsck(target)
    findings = f.run()
    return print_report(target, f, findings, args)


if __name__ == "__main__":
    sys.exit(main())
