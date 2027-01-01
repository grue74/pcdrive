#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Copies files and folders between a PC and an IDE64 disk image (ide64.hdd).

This is the part of IDE64 ImageTool without a window: hdd_gui.py is the window. The
disk itself is read and written by cfs_image.py; names are converted as PC Drive
does over PCLink (pclink.py), "dot" style:

- game.prg on the PC is GAME, type PRG, on the disk, and the other way round. A
  file without an extension has no type on the disk (IDEDOS makes such files too,
  and loads them).
- Small letters are the C64's unshifted ones, capitals its shifted ones.
- A PC name longer than 16 characters is shortened. When that gives two files of
  one copy the same name, the later ones get a number at the end.

A folder with more than SPLIT_LIMIT entries can be split on the way to the disk:
its files go into folders A to Z, 0-9 and MISC inside it, by the first character
of their names. IDE64 Manager shows no more than that, and IDEDOS itself stops at
1023.

A file that replaces another is written completely before the old one goes, so a
full disk or a cancelled copy never costs the old file.
"""

import errno
import hashlib
import io
import os
import sys
import threading
import time
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cfs_image  # noqa: E402
import pclink  # noqa: E402
from cfs_image import FTYPE_FILE, SECTOR, CfsError, CfsWriteError  # noqa: E402

CHUNK = 128 * SECTOR
SPLIT_LIMIT = 510  # the most entries of a folder IDE64 Manager shows
TEMP_NAME = b"%HDDCOPY%"  # a file being copied to the disk has this name
TEMP_SUFFIX = ".hddcopy"  # and one being copied to the PC ends in this
SPECIAL_TYPES = (b"DEL", b"REL", b"DIR", b"LNK")  # not for ordinary files
# What a Windows name can't have. These go to the private characters U+E1xx,
# which pclink.unicode_to_petscii turns back into the same PETSCII code.
WINDOWS_BAD = '<>:"/\\|?*'


class Cancelled(Exception):
    pass


# --------------------------------------------------------------------------
# Names
# --------------------------------------------------------------------------

def disk_text(raw):
    """A PETSCII name as PC text."""
    return "".join(chr(pclink.petscii_to_unicode(c)) for c in raw)


def _private(ch):
    return chr(0xE100 + pclink.unicode_to_petscii(ord(ch)))


def pc_name(name, ftype=None, windows=os.name == "nt"):
    """The PC name of a file (ftype given) or folder on the disk."""
    text = disk_text(pclink.convertc64name(name, ftype, pclink.NC_FORCEDOT))
    if not text.strip("."):  # empty, "." or ".."
        return "".join(_private(ch) for ch in text) or "_"
    if windows:
        text = "".join(_private(ch) if ch in WINDOWS_BAD else ch for ch in text)
        if text[-1] in " .":
            text = text[:-1] + _private(text[-1])
        if text.split(".")[0].rstrip().upper() in pclink.WINDOWS_RESERVED:
            text = _private(text[0]) + text[1:]
    return text


def disk_name(name, folder=False, plain=False):
    """(name, type) on the disk for a PC file or folder name. plain: capitals
    become unshifted letters too."""
    codes = [pclink.unicode_to_petscii(ord(ch)) for ch in unicodedata.normalize("NFC", name)]
    if plain:
        codes = list(pclink._fold_case(bytes(codes)))
    if folder:
        return pclink.fillname(codes, True, b"")[0], b"DIR"
    base, ftype = pclink.fillname(codes, False, b"")
    ftype = pclink._fold_case(ftype)  # GAME.PRG is a PRG as well
    if ftype in SPECIAL_TYPES:  # x.rel can't be a real REL file: keep it in the name
        base, ftype = pclink.fillname(codes, True, b"PRG")
    return base, ftype


def _numbered(name, n):
    tail = b"-%d" % n
    return name[:16 - len(tail)] + tail


def split_name(name):
    """The folder a file or folder goes into when its folder is split."""
    c = pclink._fold_case(disk_name(name)[0])[0]
    return chr(c) if 0x41 <= c <= 0x5A else "0-9" if 0x30 <= c <= 0x39 else "MISC"


# --------------------------------------------------------------------------
# Song lengths (HVSC)
# --------------------------------------------------------------------------

SONG_LENGTHS = os.path.join("DOCUMENTS", "Songlengths.md5")  # in the HVSC's folder


def load_song_lengths(path):
    """HVSC's Songlengths.md5: {md5 of the SID file: [length of each song]}."""
    lengths = {}
    with open(path, encoding="latin-1") as f:
        for line in f:
            md5, equals, times = line.strip().partition("=")
            if equals and len(md5) == 32:
                lengths[md5.lower()] = times.split()
    return lengths


def has_length_room(data):
    """True for a SID file with header version 2, where bytes 122-123 are free. In
    versions 3 and 4 they are the addresses of the second and third SID chip, and
    version 1 has music there."""
    return len(data) > 124 and data[:6] in (b"PSID\0\2", b"RSID\0\2")


def with_song_length(data, lengths):
    """A SID file with the length of its start song in the header, as converted HVSC
    copies for the IDE64 have it: byte 122 the seconds, byte 123 the minutes, both
    BCD, fractions dropped. None when the file isn't in lengths."""
    times = lengths.get(hashlib.md5(data).hexdigest())
    if not times:
        return None
    start = int.from_bytes(data[16:18], "big") - 1
    minutes, seconds = times[start if 0 <= start < len(times) else 0].split(":")
    minutes, seconds = min(int(minutes), 99), int(seconds.split(".")[0])
    bcd = bytes(n // 10 << 4 | n % 10 for n in (seconds, minutes))
    return data[:122] + bcd + data[124:]


# --------------------------------------------------------------------------
# The disk
# --------------------------------------------------------------------------

class Disk:
    """An image file and the way to its folders.

    A place on it is a tuple: () is the top; where the disk has several
    partitions the first item is a partition's number, and the rest are folder
    names in PETSCII. A place stays good when the image is read again."""

    def __init__(self, path):
        self.path = os.path.abspath(path)
        self.lock = threading.RLock()
        self._stamp = None
        self._image = None
        self.image()

    def _file_stamp(self):
        st = os.stat(self.path)
        return st.st_mtime_ns, st.st_size

    def image(self):
        """The Image, read again when another program has changed the file."""
        with self.lock:
            stamp = self._file_stamp()
            if self._image is None or stamp != self._stamp:
                self.release()
                self._image = cfs_image.Image(self.path)
                self._stamp = stamp
            return self._image

    def release(self):
        """Lets the file go after changes and notes its new date."""
        with self.lock:
            if self._image is not None:
                self._image.close()
                self._stamp = self._file_stamp()

    def close(self):
        with self.lock:
            if self._image is not None:
                self._image.close()
                self._image = None

    def folder(self, place):
        """The Folder at a place (the PartitionList at the top of a disk with
        several partitions). FileNotFoundError when it isn't there any more."""
        here = self.image().root()
        for step in place:
            if isinstance(step, int):
                here = here.child(("partition", step))
            else:
                e = next((e for e in here.entries() if e.is_dir and e.name == step), None)
                here = here.child(e.index) if e is not None else None
            if here is None:
                raise FileNotFoundError(errno.ENOENT, "The folder is not on the disk any more")
        return here

    def place_text(self, place):
        parts = []
        for step in place:
            if isinstance(step, int):
                p = next((p for p in self.image().partitions if p.number == step), None)
                parts.append(disk_text(p.name) if p is not None and p.name
                             else "partition %d" % (step + 1))
            else:
                parts.append(disk_text(step))
        return "/" + "/".join(parts)


def is_folder(here):
    """False for the list of partitions, where nothing can be written."""
    return isinstance(here, cfs_image.Folder)


def sub_folder(folder, entry):
    """folder.child() of an entry already at hand, without looking it up again."""
    if not is_folder(folder):
        return folder.child(entry.index)
    first = folder.image.address(entry.raw[0x14:0x18])
    if first is None:
        raise CfsError("the folder has no sector")
    sub = cfs_image.Folder(folder.image, folder.partition, first)
    sub.writeable = entry.writeable
    return sub


def find(folder, name, ftype):
    return folder._scan(name, ftype)[0]


def sectors_needed(size):
    """At most this many sectors for a file: its data and its tree."""
    data = (size + SECTOR - 1) // SECTOR
    return data + max(1, (data + 127) // 128) + 1


def finish_entry(folder, index, name, ftype, when):
    """Gives a copied file its name, type (b"": none, which Folder.create and rename
    would make PRG) and date, in one write. A date CFS can't hold (outside
    1980-2043) is left as it is."""
    n, off = index
    raw = bytearray(folder.image.sector(n))
    raw[off:off + 16] = name.ljust(16, b"\0")
    raw[off + 0x19:off + 0x1C] = ftype.ljust(3, b"\0")
    if 1980 <= time.localtime(when).tm_year <= 2043:
        raw[off + 0x1C:off + 0x20] = cfs_image.encode_time(when)
    folder.image.write_sector(n, raw)


# --------------------------------------------------------------------------
# A copy, or a removal
# --------------------------------------------------------------------------

def error_text(exc):
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC and "folder full" in str(exc):
        return "the folder is full (1023 entries)"
    if isinstance(exc, CfsWriteError):
        return {errno.ENOSPC: "no room left on the disk",
                errno.EROFS: "write protected",
                errno.EACCES: "protected",
                errno.EINVAL: "the C64 can't have this name"}.get(exc.errno, str(exc))
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    return str(exc) or type(exc).__name__


def is_link(path):
    """A symbolic link or a Windows junction (but not a OneDrive file, which is
    another kind of reparse point): folders like that aren't followed."""
    st = os.lstat(path)
    return os.path.islink(path) or getattr(st, "st_reparse_tag", 0) == 0xA0000003


class Job:
    """One copy or removal, run in any thread.

    log(text) gets a line for everything worth telling, progress(name, bytes) what
    is going on, and ask(name) decides about a file that is already there: "yes",
    "no", "all" (yes to this and the rest), "none" or "cancel"."""

    def __init__(self, disk, log=print, progress=None, ask=None, plain=False,
                 split=0, song_lengths=False):
        self.disk = disk
        self.log = log
        self.progress = progress or (lambda name, done: None)
        self.ask = ask or (lambda name: "no")
        self.plain = plain
        self.split = split  # split folders with more entries than this; 0: never
        self.song_lengths = song_lengths  # put HVSC's song lengths into SID files
        self._lengths = {}  # PC folder -> the song lengths for it, or None
        self.timed = self.untimed = 0  # SID files given a length, and not in the list
        self.cancel = threading.Event()
        self.files = self.errors = self.skipped = self.bytes = 0
        self._always = None  # "all" or "none", once answered
        self._made = {}  # what this copy has written: destination -> source

    # --- shared ---

    def _check(self):
        if self.cancel.is_set():
            raise Cancelled()

    def _failed(self, name, exc):
        self.errors += 1
        self.log("Error: %s: %s" % (name, error_text(exc)))

    def _skip(self, name, why):
        self.skipped += 1
        self.log("Skipped %s: %s" % (name, why))

    def _may_replace(self, name):
        answer = self._always or self.ask(name)
        if answer in ("all", "none"):
            self._always = answer
        elif answer == "cancel":
            raise Cancelled()
        if answer in ("yes", "all"):
            return True
        self._skip(name, "it is already there")
        return False

    def _run(self, work, *args):
        """Runs work(*args) with the image let go afterwards; True unless cancelled."""
        with self.disk.lock:
            try:
                self.disk.image().hold_open()
                work(*args)
                return True
            except Cancelled:
                self.log("Cancelled.")
                return False
            finally:
                self.disk.release()

    # --- PC to disk ---

    def copy_in(self, paths, place):
        """Copies PC files and folders (with all in them) into a folder of the disk."""
        return self._run(self._copy_in, paths, place)

    def _copy_in(self, paths, place):
        folder = self.disk.folder(place)
        if not is_folder(folder):
            raise CfsError("Open a partition first: files can't go beside the partitions.")
        try:
            for path in paths:
                self._in(path, folder)
        finally:
            if self.timed or self.untimed:
                self.log("Song lengths put into %d SID files%s" % (
                    self.timed, "; %d have none in HVSC's list" % self.untimed
                    if self.untimed else ""))

    def _in(self, path, folder):
        self._check()
        name = os.path.basename(path)
        try:
            if os.path.isdir(path):
                self._folder_in(path, name, folder)
            elif not os.path.isfile(path):
                self._skip(name, "not a file or folder")
            elif os.path.samefile(path, self.disk.path):
                self._skip(name, "it is this disk image")
            else:
                self._file_in(path, name, folder)
        except (OSError, CfsError) as exc:
            self._failed(name, exc)

    def _free_name(self, folder, name, ftype, path):
        """name, or numbered when this copy has already used it for another source."""
        first, n = name, 1
        while self._made.setdefault((folder.partition.number, folder.first, name, ftype),
                                    path) != path:
            name = _numbered(first, n)
            n += 1
        return name

    def _folder_in(self, path, name, folder):
        if is_link(path):
            self._skip(name, "a link to a folder")
            return
        items = sorted(os.listdir(path), key=str.lower)
        cname, ftype = disk_name(name, folder=True, plain=self.plain)
        cname = self._free_name(folder, cname, ftype, path)
        entry = find(folder, cname, ftype)
        sub = folder.mkdir(cname) if entry is None else sub_folder(folder, entry)
        if self.split and len(items) > self.split:
            self._split_in(path, name, items, sub)
            return
        for item in items:
            self._in(os.path.join(path, item), sub)

    def _split_in(self, path, name, items, folder):
        """The items of a PC folder that is too big, into folders by first letter.
        Its own folders stay beside those, unless they are too many as well."""
        folders = [i for i in items if os.path.isdir(os.path.join(path, i))]
        if len(folders) + 28 > self.split:  # A-Z, 0-9 and MISC
            folders = []
        for item in folders:
            self._in(os.path.join(path, item), folder)
        groups = {}
        beside = set(folders)
        for item in items:
            if item not in beside:
                groups.setdefault(split_name(item), []).append(item)
        made = 0
        for letter in sorted(groups):
            # more than fit under one letter: S, S-2, S-3
            for k in range(0, len(groups[letter]), self.split):
                part = letter if k == 0 else "%s-%d" % (letter, k // self.split + 1)
                # a source of its own: a real folder named A keeps that name
                cname = self._free_name(folder, disk_name(part, folder=True, plain=self.plain)[0],
                                        b"DIR", (path, part))
                entry = find(folder, cname, b"DIR")
                sub = folder.mkdir(cname) if entry is None else sub_folder(folder, entry)
                made += 1
                for item in groups[letter][k:k + self.split]:
                    self._in(os.path.join(path, item), sub)
        self.log("%s has %d entries: split into %d folders by first letter"
                 % (name, len(items), made))

    def _lengths_for(self, folder):
        """The song lengths of the HVSC a PC folder is in: from the nearest folder
        upwards with DOCUMENTS/Songlengths.md5, or None."""
        if folder not in self._lengths:
            path, parent = os.path.join(folder, SONG_LENGTHS), os.path.dirname(folder)
            if os.path.isfile(path):
                found = load_song_lengths(path)
            elif parent == folder:
                found = None
                self.log("Song lengths not added: there is no %s in the folders above"
                         % SONG_LENGTHS)
            else:
                found = self._lengths_for(parent)
            self._lengths[folder] = found
        return self._lengths[folder]

    def _timed(self, path, src):
        """What to copy for an open SID file: itself, or its data with the length."""
        data = src.read()
        lengths = self._lengths_for(os.path.dirname(os.path.abspath(path))) \
            if has_length_room(data) else None
        if lengths is not None:
            timed = with_song_length(data, lengths)
            if timed is None:
                self.untimed += 1
            else:
                self.timed += 1
                data = timed
        return io.BytesIO(data)

    def _file_in(self, path, name, folder):
        cname, ftype = disk_name(name, plain=self.plain)
        wanted = cname
        cname = self._free_name(folder, cname, ftype, path)
        if cname != wanted:
            self.log("%s is %s on the disk: another file has the same short name"
                     % (name, pc_name(cname, ftype)))

        def source():
            src = open(path, "rb")
            if self.song_lengths and name.lower().endswith(".sid"):
                with src:
                    return self._timed(path, src)
            return src

        st = os.stat(path)
        self._store(name, cname, ftype, st.st_size, st.st_mtime, source, folder)

    def _store(self, name, cname, ftype, size, when, source, folder):
        """Writes a file of size bytes into a folder as cname, ftype; source() opens
        what to read. An older file goes when the new one is complete."""
        if cfs_image.file_name_type(cname, b"PRG") is None:
            raise CfsWriteError(errno.EINVAL, name)
        old = find(folder, cname, ftype)
        if old is not None:
            if not (old.writeable and old.deleteable):
                raise CfsWriteError(errno.EROFS, name)
            if not self._may_replace(pc_name(cname, ftype)):
                return
        with source() as src:
            if sectors_needed(size) * 2 > folder.image.blocks_free(folder.partition):
                raise CfsWriteError(errno.ENOSPC, name)
            temp, n = TEMP_NAME, 1
            while find(folder, temp, b"PRG") is not None:  # left by a copy cut short
                temp = _numbered(TEMP_NAME, n)
                n += 1
            out = folder.create(temp, b"PRG")
            index = out.entry_at
            done = 0
            try:
                try:
                    while True:
                        self._check()
                        data = src.read(CHUNK)
                        if not data:
                            break
                        out.write(done, data)
                        done += len(data)
                        self.progress(name, self.bytes + done)
                finally:
                    out.close()
                if old is not None:
                    folder.delete(old.index)
                finish_entry(folder, index, cname, ftype, when)
            except BaseException:  # nothing half copied stays
                folder.delete(index)
                raise
        self.files += 1
        self.bytes += done

    # --- disk to PC ---

    def copy_out(self, place, indexes, target):
        """Copies entries of a folder of the disk (with all in them) into a PC folder."""
        return self._run(self._copy_out, place, indexes, target)

    def _copy_out(self, place, indexes, target):
        folder = self.disk.folder(place)
        wanted = set(indexes)
        for e in list(folder.entries()):
            if e.index in wanted:
                self._out(folder, e, target, ())

    def _out(self, folder, e, target, above):
        self._check()
        name = pc_name(e.name, None if e.is_dir else e.type_name)
        try:
            if e.is_dir:
                self._folder_out(folder, e, name, target, above)
            elif e.ftype != FTYPE_FILE:
                self._skip(name, "a %s entry, not a file the PC can have"
                           % (disk_text(e.type_name).upper() or "DEL"))
            else:
                self._file_out(folder, e, name, target)
        except (OSError, CfsError) as exc:
            self._failed(name, exc)

    def _free_path(self, target, name, source, folder):
        """The PC path for name: another one when this copy has used it already
        (Windows takes Game and game for the same), or when a folder is in a
        file's way or a file in a folder's."""
        base, ext = (name, "") if folder else os.path.splitext(name)
        n = 1
        while True:
            path = os.path.join(target, name)
            blocked = os.path.lexists(path) and os.path.isdir(path) != folder
            if not blocked and self._made.setdefault(os.path.normcase(path), source) == source:
                return path
            n += 1
            name = "%s (%d)%s" % (base, n, ext)

    def _folder_out(self, folder, e, name, target, above):
        sub = sub_folder(folder, e)
        if sub.first in above or len(above) > 64:
            raise CfsError("the disk is damaged here: a folder inside itself")
        path = self._free_path(target, name, (sub.partition.number, sub.first), True)
        os.makedirs(path, exist_ok=True)
        for item in list(sub.entries()):
            if item.is_dir and sub.image.address(item.raw[0x14:0x18]) == sub.partition.deleted:
                continue  # %DELETED  FILES%: only when picked by hand
            self._out(sub, item, path, above + (sub.first,))

    def _file_out(self, folder, e, name, target):
        path = self._free_path(target, name, (folder.partition.number, e.index), False)
        if os.path.basename(path) != name:
            self.log("%s is %s on the PC: the name was taken" % (name, os.path.basename(path)))
        if os.path.exists(path):
            if os.path.samefile(path, self.disk.path):
                self._skip(name, "it would replace this disk image")
                return
            if not self._may_replace(os.path.basename(path)):
                return
        temp = path + TEMP_SUFFIX
        src = cfs_image.File(folder.image, e)
        try:
            with open(temp, "wb") as out:
                buf = bytearray()
                for i in range((e.size + SECTOR - 1) // SECTOR):
                    buf += src.sector(i)
                    if len(buf) >= CHUNK:
                        self._check()
                        out.write(buf)
                        buf.clear()
                        self.progress(name, self.bytes + (i + 1) * SECTOR)
                out.write(buf)
                out.truncate(e.size)
            if e.mtime is not None:
                os.utime(temp, (e.mtime, e.mtime))
            os.replace(temp, path)
        except BaseException:
            if os.path.exists(temp):
                os.remove(temp)
            raise
        finally:
            src.close()
        self.files += 1
        self.bytes += e.size

    # --- on the disk ---

    def make_folder(self, place, name):
        """A new folder on the disk, named as a PC folder of that name would be."""
        def work():
            folder = self.disk.folder(place)
            if not is_folder(folder):
                raise CfsError("Open a partition first.")
            folder.mkdir(disk_name(name, folder=True, plain=self.plain)[0])
        return self._run(work)

    def remove(self, place, indexes):
        """Deletes entries of a folder of the disk, folders with all in them."""
        def work():
            folder = self.disk.folder(place)
            if not is_folder(folder):
                raise CfsError("A partition can't be deleted here.")
            wanted = set(indexes)
            for e in list(folder.entries()):
                if e.index in wanted:
                    self._remove(folder, e, ())
        return self._run(work)

    def _remove(self, folder, e, above):
        self._check()
        name = pc_name(e.name, None if e.is_dir else e.type_name)
        self.progress(name, 0)
        try:
            if e.is_dir:
                sub = sub_folder(folder, e)
                if sub.first == folder.partition.deleted or not e.deleteable:
                    raise CfsWriteError(errno.EACCES, name)
                if sub.first in above or len(above) > 64:
                    raise CfsError("the disk is damaged here: a folder inside itself")
                for item in list(sub.entries()):
                    self._remove(sub, item, above + (sub.first,))
                folder.rmdir(e.index)
            else:
                folder.delete(e.index)
                self.files += 1
        except (OSError, CfsError) as exc:
            self._failed(name, exc)
