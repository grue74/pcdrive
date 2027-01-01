#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Reads and writes IDE64 CFS 0.11 disk images (ide64.hdd): partitions, folders
and files.

Parts of this are a Python translation of fusecfs 2.0.4, the CFS 0.11 FUSE
driver, Copyright (C) 2005-2020 Kajtar Zsolt (Soci/Singular): offset_from,
offset_to, get_dir_next, set_dir_next, get_treelink, set_treelink,
read_tree_search, the sector interleave of cfs011_read, the free count of
cfs011_statfs, and for writing find_free_sector, free_this_sector,
fill_in_time, is_valid_name_type, cfs011_create, cfs011_write, cfs011_mkdir,
delete_entry, cfs011_unlink and cfs011_rmdir. Like fusecfs, this file is free
software under the GNU General Public License, version 2 or (at your option)
any later version.

The layout follows the CFS 0.11 description
(https://singularcrew.hu/idedos/cfs.html) and, where it leaves things open, the
author's own FUSE driver fusecfs 2.0.4 (cfs011mount.c, block.c), whose routines
are named in the comments:

- 512-byte sectors. A sector address is 4 bytes, high byte first: bit 6 of
  byte 0 marks an LBA address (28 bits: byte 0 bits 3-0, then bytes 1-3);
  without it the address is cylinder/head/sector in the disk's geometry, and
  sector 0 means "no sector" (offset_from). Bits 7, 5 and 4 of byte 0 carry
  other things (hidden, slices) and are not part of the address.
- Sector 0: "C64 CFS V 0.11B " at 8, the geometry at 4 (on an LBA disk the
  number of sectors), the partition directory at $18 and its backup at $1C
  (the disk's last sector), a disk label at $20, and a PC partition record
  of type $CF from sector 1 to the end. A copy of only that PC partition
  (dd of /dev/sdb1 rather than /dev/sdb) starts at sector 1, the partition
  directory: it is read as if sector 0 were there (disk_layout).
- The partition directory: 16 entries of 32 bytes. Valid CFS partition:
  bit 7 at $10 and (byte $14 & $B0) == $10; root folder at $1C, the usage
  bitmap at the partition start (+1 when bit 7 at $1C is set), repeated
  every 4096 sectors.
- A folder: a chain of sectors of 16 entries; the next sector's address is
  spread over bits 5-4 of byte $14 of the 16 entries (get_dir_next). The first
  entry is the folder's label (type DIR, not closed).
- A file's data: a tree of 512-byte nodes with 128 data sector addresses each
  and 8 child nodes, whose addresses are spread over bits 5-4 of the data
  addresses (get_treelink); a file position is found with read_tree_search.
  The bytes of a data sector are stored interleaved: byte k of the sector is
  at (k >> 7) + ((k & 127) << 2) (cfs011_read).

Beyond fusecfs, the changes IDEDOS 0.91 makes with its own commands, as measured
in VICE: R (rename and move), L (lock), EH (hide), R-H (a folder's header) and
links (files of type LNK holding a path, written with ",J,W").

    python cfs_image.py ide64.hdd            list every partition and folder
"""

import errno
import os
import sys
import threading
import time

SECTOR = 512
SIGNATURE = b"C64 CFS V 0.11B "
NULL = None  # "no sector"

FTYPE_DEL, FTYPE_FILE, FTYPE_REL, FTYPE_DIR, FTYPE_LNK = range(5)
TYPE_CODES = {b"SEQ": 1, b"PRG": 2, b"USR": 3, b"REL": 4}  # as cbm_image.Entry


LINK_MAX = SECTOR  # a link's path is one raw sector (not interleaved)
LOCK_BITS = 0x50  # L toggles these attribute bits: writable ($10) and deletable ($40)


class CfsError(Exception):
    pass


class CfsWriteError(OSError):
    """A change the disk refuses; errno says why (ENOSPC, EEXIST, EACCES, ...)."""

    def __init__(self, code, what):
        OSError.__init__(self, code, "%s: %s" % (what, os.strerror(code)))


def is_cfs_file(path):
    """True when the file at path is a CFS 0.11 disk (or a copy of its PC partition)."""
    try:
        disk_layout(path)
    except (OSError, CfsError):
        return False
    return True


COMPRESSED = {b"\x1f\x8b": "gzip", b"PK\x03\x04": "zip", b"7z\xbc\xaf": "7-Zip",
              b"\xfd7zXZ": "xz", b"BZh": "bzip2"}


def _lba(b):
    """The sector an LBA address names (bit 6 of byte 0 set), or None."""
    if not b[0] & 0x40:
        return None
    return (b[0] & 0x0F) << 24 | b[1] << 16 | b[2] << 8 | b[3]


def _lba_bytes(n):
    return bytes([0x40 | (n >> 24 & 0x0F), n >> 16 & 0xFF, n >> 8 & 0xFF, n & 0xFF])


def boot_for_partition_copy(read, file_sectors):
    """A copy of only the card's $CF PC partition starts at the card's sector 1,
    the CFS partition directory, and lacks sector 0. read(k) gives the file's
    sector k. Returns the sector 0 such a copy lacks, made as IDEDOS makes it
    (the disk label, which isn't in the copy, as spaces), or None when the
    file's sector 0 is not a partition directory whose root folders are where
    it says, one sector on. The disk is taken to end where the file does."""
    table = read(0)
    found = False
    for i in range(16):
        e = table[i * 32:(i + 1) * 32]
        if not e[0x10] & 0x80 or (e[0x14] & 0xB0) != 0x10:
            continue  # not valid, or not CFS
        start, end, root = _lba(e[0x10:0x14]), _lba(e[0x14:0x18]), _lba(e[0x1C:0x20])
        if None in (start, end, root) or not 2 <= start <= root < end:
            return None
        if root - 1 < file_sectors:
            label = read(root - 1)  # a folder's label: type DIR, not closed, its own address
            if label[0x18] & 0x87 != FTYPE_DIR or _lba(label[0x10:0x14]) != root:
                return None
            found = True
    if not found:
        return None
    return make_boot(file_sectors + 1, b"")


def make_boot(total, label):
    """Sector 0 of an LBA disk of total sectors, as IDEDOS makes it. label: PETSCII."""
    last = total - 1
    boot = bytearray(SECTOR)
    boot[4:8] = _lba_bytes(total)
    boot[8:24] = SIGNATURE
    boot[0x18:0x1C] = _lba_bytes(1)
    boot[0x1C:0x20] = _lba_bytes(last)
    boot[0x20:0x30] = label.ljust(16)
    rec = 0x1BE  # the PC partition record: type $CF, sector 1 to the end
    boot[rec + 1:rec + 4] = b"\x00\x02\x00"
    boot[rec + 4] = 0xCF
    c, rest = divmod(last, 16 * 63)
    h, s = divmod(rest, 63)
    boot[rec + 5:rec + 8] = b"\x0f\xff\xff" if c > 1023 else bytes([h, (s + 1) | (c >> 8) << 6,
                                                                    c & 0xFF])
    boot[rec + 8:rec + 12] = (1).to_bytes(4, "little")
    boot[rec + 12:rec + 16] = (total - 1).to_bytes(4, "little")
    boot[0x1FE:0x200] = b"\x55\xaa"
    return bytes(boot)


def disk_layout(path):
    """How the file holds the disk: (skew, boot). (0, None): sector n at byte
    n * 512, the usual. (1, boot): a copy of the PC partition only, sector n at
    (n - 1) * 512, and boot the sector 0 it lacks. Anything else raises CfsError
    saying what the file looks like."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        def read(k):
            f.seek(k * SECTOR)
            return f.read(SECTOR).ljust(SECTOR, b"\0")
        first = read(0)
        if first[8:24] == SIGNATURE:
            return 0, None
        boot = boot_for_partition_copy(read, size // SECTOR)
    if boot is not None:
        return 1, boot
    for magic, name in COMPRESSED.items():
        if first.startswith(magic):
            raise CfsError("not a CFS 0.11 disk but a %s file: unpack it first" % name)
    raise CfsError("not a CFS 0.11 disk (no signature at byte 8, and it doesn't start with "
                   "a CFS partition table either)")


def decode_time(t):
    """The packed date of an entry as a POSIX time (local), or None when unset."""
    day = t[3] & 0x1F
    if not day:
        return None
    month = ((t[0] >> 4) & 0x0C) | (t[1] >> 6)
    year = 1980 + (t[2] & 0x3F)
    hour = ((t[2] >> 3) & 0x18) | (t[3] >> 5)
    minute, second = t[1] & 0x3F, t[0] & 0x3F
    if not 1 <= month <= 12 or hour > 23 or minute > 59 or second > 59:
        return None
    try:
        return int(time.mktime((year, month, day, hour, minute, second, 0, 0, -1)))
    except (OverflowError, ValueError):
        return None


def encode_time(when=None):
    """fill_in_time(): a POSIX time (now when None) as the 4 packed date bytes."""
    t = time.localtime(time.time() if when is None else when)
    year = (t.tm_year - 1980) % 100
    return bytes([(t.tm_sec % 60) | ((t.tm_mon << 4) & 0xC0),
                  (t.tm_min | (t.tm_mon << 6)) & 0xFF,
                  (year | ((t.tm_hour << 3) & 0xC0)) & 0xFF,
                  (t.tm_mday | (t.tm_hour << 5)) & 0xFF])


BAD_NAME = b"*?:=,"
BAD_TYPE = b"*?:=,<> "
SHORT_TYPES = {b"P": b"PRG", b"S": b"SEQ", b"U": b"USR"}


def file_name_type(name, ftype):
    """is_valid_name_type(): a new file's name and type as stored, or None when
    IDEDOS couldn't have them. A one-letter type P, S or U is spelled out; no type
    (or *) is PRG. New files can't be DEL, REL, DIR or LNK."""
    name = bytes(name)
    ftype = bytes(ftype or b"").rstrip(b"*") or b"PRG"
    ftype = SHORT_TYPES.get(ftype, ftype)
    if not 0 < len(name) <= 16 or any(c in BAD_NAME or c == 0 for c in name):
        return None
    if len(ftype) > 3 or any(c in BAD_TYPE or c == 0 for c in ftype) or len(ftype) == 1:
        return None
    if ftype in (b"DEL", b"REL", b"DIR", b"LNK"):
        return None
    return name, ftype


def _set_slices(raw, first, stride, address):
    """set_dir_next(), set_treelink(): spreads a 4-byte address (None: no sector)
    over bits 5-4 of 16 bytes, the reverse of _slices."""
    address = address or bytes(4)
    for j in range(16):
        bits = (address[3 - j // 4] >> (6 - 2 * (j % 4))) & 3
        at = first + j * stride
        raw[at] = (raw[at] & ~0x30 & 0xFF) | (bits << 4)


def text(raw):
    """A name or type: it ends at the first zero byte, and what follows is
    left over from an older name (IDEDOS doesn't clear it)."""
    return bytes(raw).split(b"\0", 1)[0]


def _slices(raw, first, stride):
    """An address spread as 2-bit slices over bits 5-4 of 16 bytes: raw[first],
    raw[first + stride], ... (get_dir_next, get_treelink). Entries 13-16 give
    byte 0 of the address, entries 1-4 byte 3; the first of each four is high."""
    out = bytearray(4)
    for j in range(16):
        bits = (raw[first + j * stride] >> 4) & 3
        out[3 - j // 4] |= bits << (6 - 2 * (j % 4))
    return bytes(out)


class Entry:
    """One 32-byte folder entry, with what pclink.py needs from cbm_image.Entry."""

    def __init__(self, raw, index):
        self.raw = raw
        self.index = index  # (folder sector, offset): finds the entry again
        attr = raw[0x18]
        self.ftype = attr & 7
        self.closed = bool(attr & 0x80)
        self.deleteable = bool(attr & 0x40)
        self.readable = bool(attr & 0x20)
        self.writeable = bool(attr & 0x10)
        self.executable = bool(attr & 0x08)
        self.locked = not self.writeable
        self.hidden = bool(raw[0x14] & 0x80)
        self.name = text(raw[:16])
        self.type_name = text(raw[0x19:0x1C])
        if self.ftype == FTYPE_DIR:
            self.type_name = b"DIR"
        self.is_dir = self.ftype == FTYPE_DIR
        if self.ftype == FTYPE_REL:  # 3 bytes; $13 is the record length
            self.size = raw[0x10] | raw[0x11] << 8 | raw[0x12] << 16
            self.record_length = raw[0x13]
        elif self.ftype in (FTYPE_FILE, FTYPE_LNK):
            self.size = int.from_bytes(raw[0x10:0x14], "little")
            self.record_length = 0
        else:
            self.size = 0
            self.record_length = 0
        self.type_code = TYPE_CODES.get(self.type_name, 2 if self.ftype == FTYPE_FILE else 0)
        if self.ftype == FTYPE_DEL:
            self.type_code = 0
        self.blocks = (self.size + 253) // 254
        self.mtime = decode_time(raw[0x1C:0x20])

    def __repr__(self):
        return "<cfs %r,%s %d bytes>" % (self.name, self.type_name.decode("latin-1"), self.size)


class Partition:
    def __init__(self, number, raw, image):
        self.number = number
        self.name = text(raw[:16])
        self.start = image.address(raw[0x10:0x14])
        self.end = image.address(raw[0x14:0x18])
        self.root = image.address(raw[0x1C:0x20])
        self.bitmap = None if self.start is None else self.start + (raw[0x1C] >> 7)
        self.hidden = bool(raw[0x10] & 0x20)
        self.writeable = bool(raw[0x10] & 0x10)
        self.deleted = image.address(raw[0x18:0x1C])  # the %DELETED  FILES% folder
        self.free = None  # free blocks, once counted


class Image:
    """A CFS disk image file, read a sector at a time (it can be gigabytes)."""

    CACHE = 256

    def __init__(self, path):
        self.path = path
        # skew 1: a copy of the PC partition only, sector n at (n - 1) * 512, and
        # self.boot the sector 0 it lacks (disk_layout)
        self.skew, self.boot = disk_layout(path)
        self.size = os.path.getsize(path) + self.skew * SECTOR  # the disk's bytes there
        self.cache = {}
        self.lock = threading.RLock()  # one change at a time
        self._wfh = None  # the image file opened for writing, on the first change
        self._rfh = None  # and for reading, while hold_open() is in force
        boot = self.sector(0)
        if boot[8:24] != SIGNATURE:
            raise CfsError("not a CFS 0.11 disk")
        # offset_geometry(): the last sector's address gives the CHS geometry
        g = boot[4:8]
        self.heads = (g[0] & 0x4F) + 1
        self.cylinders = (g[1] << 8) + g[2]
        self.sectors = g[3]
        self.lba = bool(self.heads & 0x40)
        if not self.lba and (self.heads == 0 or self.sectors == 0):
            raise CfsError("bad disk geometry")
        table = self.address(boot[0x18:0x1C])
        backup = self.address(boot[0x1C:0x20])
        raw = self.sector(table) if self._exists(table) else None
        if raw is None and self._exists(backup):
            raw = self.sector(backup)
        if raw is None:
            raise CfsError("no partition directory")
        self.partitions = []
        for i in range(16):
            e = raw[i * 32:(i + 1) * 32]
            if not (e[0x10] & 0x80) or (e[0x14] & 0xB0) != 0x10:
                continue  # not valid, or not CFS
            p = Partition(i, e, self)
            if None in (p.start, p.end, p.root) or not p.start <= p.root < p.end:
                continue
            self.partitions.append(p)
        if not self.partitions:
            raise CfsError("no CFS partition")

    def _exists(self, n):
        return n is not None and (n + 1) * SECTOR <= self.size

    def address(self, b):
        """offset_from(): the sector a 4-byte address names, or None."""
        head = b[0] & 0x0F
        cylinder = (b[1] << 8) + b[2]
        sector = b[3]
        if b[0] & 0x40:
            return sector + (cylinder << 8) + (head << 24)
        if self.__dict__.get("sectors") is None:  # reading the boot sector itself
            return None
        if sector == 0 or sector > self.sectors or head >= self.heads \
                or cylinder > self.cylinders:
            return None
        return (cylinder * self.heads + head) * self.sectors + sector - 1

    def sector(self, n):
        """Sector n; past the end of the file it reads as zeros (block_read).
        Under the lock: a change in progress (another link) finishes first."""
        if n < self.skew:
            return self.boot
        with self.lock:
            data = self.cache.get(n)
            if data is not None:
                return data
            data = self.read_raw(n)
            if data is None:
                with open(self.path, "rb") as f:
                    f.seek((n - self.skew) * SECTOR)
                    data = f.read(SECTOR).ljust(SECTOR, b"\0")
            if len(self.cache) >= self.CACHE:
                self.cache.pop(next(iter(self.cache)))
            self.cache[n] = data
            return data

    def hold_open(self):
        """Keeps the image file open until close(). Opening it for each sector costs
        milliseconds on Windows (virus scanners look at every open of a big file)."""
        with self.lock:
            if self._rfh is None:
                self._rfh = open(self.path, "rb", buffering=0)

    def read_raw(self, n):
        """Sector n as stored, through a handle that is open already; None when
        there is none."""
        with self.lock:
            f = self._wfh or self._rfh
            if f is None:
                return None
            f.seek((n - self.skew) * SECTOR)
            return f.read(SECTOR).ljust(SECTOR, b"\0")

    def offset_to(self, n):
        """offset_to(): the 4-byte address of sector n (LBA, or CHS on a CHS disk)."""
        if self.lba:
            return bytes([0x40 | ((n >> 24) & 0x0F), (n >> 16) & 0xFF, (n >> 8) & 0xFF,
                          n & 0xFF])
        track, sector = divmod(n, self.sectors)
        cylinder, head = divmod(track, self.heads)
        return bytes([head, cylinder >> 8, cylinder & 0xFF, sector + 1])

    def insert_address(self, raw, at, n):
        """offset_insert(): writes sector n's address at raw[at], keeping the
        bits of byte 0 that aren't part of it (7: hidden, 5-4: slices)."""
        a = self.offset_to(n) if n is not None else bytes(4)
        raw[at] = (raw[at] & 0xB0) | a[0]
        raw[at + 1:at + 4] = a[1:]

    # --- writing ---------------------------------------------------------------

    def write_sector(self, n, data):
        """Writes a whole sector, through the cache."""
        data = bytes(data)
        if len(data) != SECTOR or n is None or n * SECTOR >= self.size or n < self.skew:
            raise CfsWriteError(errno.EIO, "sector %r" % n)
        if self._wfh is None:
            try:
                self._wfh = open(self.path, "r+b")
            except OSError as exc:
                raise CfsWriteError(errno.EROFS if exc.errno in (errno.EACCES, errno.EPERM)
                                    else exc.errno or errno.EIO, self.path)
        self._wfh.seek((n - self.skew) * SECTOR)
        self._wfh.write(data)
        self._wfh.flush()  # other handles (File, a new Image) read it from the file
        if n in self.cache or len(self.cache) < self.CACHE:
            self.cache[n] = data

    def flush(self):
        if self._wfh is not None:
            self._wfh.flush()

    def close(self):
        with self.lock:
            for f in (self._wfh, self._rfh):
                if f is not None:
                    f.close()
            self._wfh = self._rfh = None

    def _bitmap_of(self, partition, n):
        """The bitmap sector and bit number of sector n (or of its group)."""
        rel = n - partition.start
        return partition.bitmap + (rel & ~0xFFF), rel & 0xFFF

    def allocate(self, partition, near, data):
        """find_free_sector(): takes a free sector and marks it used. A data sector
        goes in group positions 128-4095, from near on in near's group, else in
        the next groups, then the groups before; when no data space is left, and
        always for folders and tree nodes, positions 2-4095 are searched the same
        way. Positions 0 and 1 of a group are never used. (fusecfs leaves the
        partition's first group out of the backward search; this doesn't.)"""
        p = partition
        if near is None or not p.start <= near < p.end:
            near = p.start
        group0 = near - ((near - p.start) & 0xFFF)
        fraction = near - group0
        for zone in ((128, 2) if data else (2,)):
            first = max(zone, fraction) if zone == 128 else zone
            groups = list(range(group0, p.end, 4096))
            groups += list(range(group0, p.start - 1, -4096))
            for i, group in enumerate(groups):
                start = first if i == 0 else zone
                bitmap = group + (p.bitmap - p.start)
                if bitmap * SECTOR >= self.size:
                    continue
                bits = self.sector(bitmap)
                b = self._first_free(bits, start, min(4096, p.end - group))
                if b is not None:
                    raw = bytearray(bits)
                    raw[b >> 3] &= ~(0x80 >> (b & 7)) & 0xFF
                    self.write_sector(bitmap, raw)
                    if p.free is not None:
                        p.free -= 2
                    return group + b
        raise CfsWriteError(errno.ENOSPC, "partition %d" % (p.number + 1))

    @staticmethod
    def _first_free(bits, b, end):
        while b < end:
            byte = bits[b >> 3]
            if not byte:
                b = (b | 7) + 1
                continue
            if (byte << (b & 7)) & 0x80:
                return b
            b += 1
        return None

    def free_sector(self, partition, n):
        """free_this_sector(): marks sector n free (nothing outside the partition,
        and never a group's positions 0 and 1)."""
        p = partition
        if n is None or not p.start <= n < p.end:
            return
        bitmap, b = self._bitmap_of(p, n)
        if b < 2:
            return
        raw = bytearray(self.sector(bitmap))
        if not raw[b >> 3] & (0x80 >> (b & 7)):
            raw[b >> 3] |= 0x80 >> (b & 7)
            self.write_sector(bitmap, raw)
            if p.free is not None:
                p.free += 2

    def new_empty(self, partition, near):
        """create_empty(): a zeroed sector for a folder or a tree node."""
        n = self.allocate(partition, near, False)
        self.write_sector(n, bytes(SECTOR))
        return n

    def root(self):
        """What the image shows as a folder: the partition's root when there is one
        CFS partition, else a folder with one subfolder per partition."""
        if len(self.partitions) == 1:
            return Folder(self, self.partitions[0], self.partitions[0].root)
        return PartitionList(self)

    def blocks_free(self, partition):
        """Free 256-byte blocks, from the usage bitmaps (cfs011_statfs counts sectors).
        Counted once: a changed image file is read again as a new Image."""
        if partition.free is not None:
            return partition.free
        free = 0
        n = partition.bitmap
        while n is not None and n < partition.end and n * SECTOR < self.size:
            data = self.sector(n)
            free += sum(bin(b).count("1") for b in data)
            free -= (data[0] >> 7) + ((data[0] >> 6) & 1)
            n += 4096
        partition.free = free * 2
        return partition.free


class PartitionList:
    """The top of an image with several CFS partitions: one folder each."""

    def __init__(self, image):
        self.image = image

    def entries(self):
        for p in self.image.partitions:
            raw = bytearray(32)
            raw[:len(p.name)] = p.name
            raw[0x18] = 0x80 | 0x20 | 0x08 | FTYPE_DIR | (0x10 if p.writeable else 0)
            raw[0x14] = 0x80 if p.hidden else 0
            e = Entry(bytes(raw), ("partition", p.number))
            if not e.name:
                e.name = ("PARTITION %d" % (p.number + 1)).encode()  # (not b"" %: Python 3.4)
            yield e

    def child(self, index):
        for p in self.image.partitions:
            if index == ("partition", p.number):
                return Folder(self.image, p, p.root)
        return None

    def open(self, index):
        raise CfsError("not a file")

    def disk_name(self):
        return b"IDE64 DISK"

    def disk_id(self):
        return b"CFS  "

    def blocks_free(self):
        return sum(self.image.blocks_free(p) for p in self.image.partitions)


class Folder:
    """A CFS folder: its entries in disk order, and the files and folders in it."""

    MAX_SECTORS = 4096  # a chain longer than this is broken (fusecfs stops at 64)

    def __init__(self, image, partition, first):
        self.image = image
        self.partition = partition
        self.first = first
        self.label = None
        self.writeable = True  # False: the folder's entry is locked (L), nothing changes in it

    def _sectors(self):
        seen = set()
        n = self.first
        while n is not None and n not in seen and len(seen) < self.MAX_SECTORS:
            seen.add(n)
            data = self.image.sector(n)
            yield n, data
            n = self.image.address(_slices(data, 0x14, 32))

    def all_entries(self):
        """Every used entry, the label included."""
        for n, data in self._sectors():
            for off in range(0, SECTOR, 32):
                raw = data[off:off + 32]
                e = Entry(raw, (n, off))
                if e.ftype == FTYPE_DIR and not e.closed:
                    if self.label is None:
                        self.label = e
                    continue
                if not e.closed:
                    continue  # a free entry
                yield e

    def entries(self):
        """What a listing shows, in disk order: files, folders and links (and any
        other closed entry, as it is); hidden ones are flagged (the listing leaves
        them out)."""
        return self.all_entries()

    def _find(self, index):
        if not isinstance(index, tuple) or len(index) != 2 or index[0] == "partition":
            return None
        for e in self.all_entries():
            if e.index == index:
                return e
        return None

    def child(self, index):
        """The folder an entry names, or None when it isn't a folder here."""
        e = self._find(index)
        if e is None or not e.is_dir:
            return None
        first = self.image.address(e.raw[0x14:0x18])
        if first is None:
            return None
        folder = Folder(self.image, self.partition, first)
        folder.writeable = e.writeable
        return folder

    def open(self, index):
        e = self._find(index)
        if e is None or e.ftype != FTYPE_FILE:
            raise CfsError("not a file that can be read")
        return File(self.image, e)

    def disk_name(self):
        if self.label is None:
            for _ in self.all_entries():
                break
        name = self.label.name if self.label is not None else b""
        if not name.strip(b" \0"):
            name = self.partition.name
        return name

    def disk_id(self):
        return b"CFS  "

    def blocks_free(self):
        return self.image.blocks_free(self.partition)

    # --- writing (fusecfs cfs011_create, cfs011_mkdir, cfs011_unlink, cfs011_rmdir) --

    MAX_WRITE_SECTORS = 64  # extend_dir(): IDEDOS 0.91 also stops at 64 (measured)

    def _check_writable(self):
        p = self.partition
        if not p.writeable:
            raise CfsWriteError(errno.EROFS, "partition %d" % (p.number + 1))
        if self.first == p.deleted:
            raise CfsWriteError(errno.EACCES, "%DELETED  FILES%")
        if not self.writeable:
            raise CfsWriteError(errno.EROFS, "a locked folder")

    def _scan(self, name, ftype):
        """resolve_path() for one name: the closed entry with this name and type
        (None: any type), the first free entry, the folder's sector count and its
        last sector."""
        found = free = last = None
        count = 0
        for n, data in self._sectors():
            count += 1
            last = n
            for off in range(0, SECTOR, 32):
                attr = data[off + 0x18]
                if not attr & 0x80 or attr & 7 == FTYPE_DEL:
                    if attr & 0x87 == 0 and free is None:
                        free = (n, off)
                    continue
                if found is None and text(data[off:off + 16]) == name:
                    e = Entry(data[off:off + 32], (n, off))
                    if ftype is None or e.type_name == ftype:
                        found = e
        return found, free, count, last

    def _new_entry(self, free, count, last):
        """A free entry, or extend_dir(): a new sector at the end of the folder."""
        if free is not None:
            return free
        if count >= self.MAX_WRITE_SECTORS:
            raise CfsWriteError(errno.ENOSPC, "folder full")
        n = self.image.new_empty(self.partition, last)
        raw = bytearray(self.image.sector(last))
        _set_slices(raw, 0x14, 32, self.image.offset_to(n))
        self.image.write_sector(last, raw)
        return n, 0

    def _write_entry(self, at, name, ftype, root, attr):
        n, off = at
        raw = bytearray(self.image.sector(n))
        raw[off:off + 16] = name.ljust(16, b"\0")
        raw[off + 0x10:off + 0x14] = bytes(4)
        raw[off + 0x14] &= 0x7F  # not hidden
        self.image.insert_address(raw, off + 0x14, root)
        raw[off + 0x18] = attr
        raw[off + 0x19:off + 0x1C] = ftype.ljust(3, b"\0")
        raw[off + 0x1C:off + 0x20] = encode_time()
        self.image.write_sector(n, raw)

    def create(self, name, ftype):
        """A new empty file, open for writing: name and type as C64 bytes (see
        file_name_type). Its entry stays "not closed" until the WriteFile is closed,
        as IDEDOS does while it saves."""
        image = self.image
        with image.lock:
            self._check_writable()
            checked = file_name_type(name, ftype)
            if checked is None:
                raise CfsWriteError(errno.EINVAL, "name")
            name, ftype = checked
            found, free, count, last = self._scan(name, ftype)
            if found is not None:
                raise CfsWriteError(errno.EEXIST, name.decode("latin-1"))
            at = self._new_entry(free, count, last)
            root = image.new_empty(self.partition, at[0])  # the file's tree root
            self._write_entry(at, name, ftype, root, 0x79)
            image.flush()
            raw = image.sector(at[0])[at[1]:at[1] + 32]
            return WriteFile(image, self.partition, Entry(raw, at))

    def open_write(self, index, truncate):
        """An existing file, open for writing (and emptied when truncate)."""
        image = self.image
        with image.lock:
            self._check_writable()
            e = self._find(index)
            if e is None or e.ftype != FTYPE_FILE:
                raise CfsWriteError(errno.EISDIR if e is not None and e.is_dir
                                    else errno.ENOENT, "file")
            if not e.writeable:  # locked: IDEDOS answers WRITE PROTECT ON
                raise CfsWriteError(errno.EROFS, e.name.decode("latin-1"))
            f = WriteFile(image, self.partition, e)
            if truncate:
                f.truncate(0)
            f.mark_open()
            return f

    def mkdir(self, name):
        """cfs011_mkdir(): a new subfolder; its label is written before its entry."""
        image = self.image
        with image.lock:
            self._check_writable()
            if file_name_type(name, b"PRG") is None:
                raise CfsWriteError(errno.EINVAL, "name")
            name = bytes(name)
            found, free, count, last = self._scan(name, b"DIR")
            if found is not None:
                raise CfsWriteError(errno.EEXIST, name.decode("latin-1"))
            at = self._new_entry(free, count, last)
            folder = image.allocate(self.partition, at[0], False)
            label = bytearray(SECTOR)
            label[:16] = name.ljust(16, b" ")
            label[0x10:0x14] = image.offset_to(folder)
            label[0x14:0x18] = image.offset_to(self.first)
            label[0x18] = 0x7B
            label[0x19:0x1C] = b"DIR"
            label[0x1C:0x20] = encode_time()
            image.write_sector(folder, label)
            self._write_entry(at, name, b"DIR", folder, 0xFB)
            image.flush()
            return Folder(image, self.partition, folder)

    def _previous(self, n):
        """The folder sector before sector n in the chain, or None for the first."""
        prev = None
        for m, _ in self._sectors():
            if m == n:
                return prev
            prev = m
        return None

    def _remove_entry(self, at):
        """delete_entry(): frees the entry; a sector left with no entry is taken
        out of the chain and freed (never the first, with the label)."""
        image = self.image
        n, off = at
        raw = bytearray(image.sector(n))
        prev = self._previous(n)
        others = any(raw[o + 0x18] & 0x80 for o in range(0, SECTOR, 32) if o != off)
        if prev is not None and not others:
            nxt = _slices(raw, 0x14, 32)
            before = bytearray(image.sector(prev))
            _set_slices(before, 0x14, 32, nxt if image.address(nxt) is not None else None)
            image.write_sector(prev, before)
            image.free_sector(self.partition, n)
            return
        raw[off + 0x18] &= 0x78
        image.write_sector(n, raw)

    def delete(self, index):
        """cfs011_unlink(): scratches a file or link and frees its sectors (as
        IDEDOS 0.91 does: nothing goes to %DELETED  FILES%)."""
        image = self.image
        with image.lock:
            self._check_writable()
            e = self._find(index)
            if e is None:
                raise CfsWriteError(errno.ENOENT, "file")
            if e.is_dir:
                raise CfsWriteError(errno.EISDIR, e.name.decode("latin-1"))
            if not e.deleteable:
                raise CfsWriteError(errno.EACCES, e.name.decode("latin-1"))
            root = image.address(e.raw[0x14:0x18])
            self._remove_entry(e.index)  # the entry first: a crash leaves lost sectors
            if e.ftype in (FTYPE_FILE, FTYPE_REL) and root is not None:
                WriteFile.free_tree(image, self.partition, root, 0, 0, 1, set())
            if e.ftype in (FTYPE_FILE, FTYPE_REL, FTYPE_LNK):
                image.free_sector(self.partition, root)
            image.flush()

    def rmdir(self, index):
        """cfs011_rmdir(): removes an empty subfolder."""
        image = self.image
        with image.lock:
            self._check_writable()
            e = self._find(index)
            if e is None or not e.is_dir:
                raise CfsWriteError(errno.ENOTDIR, "folder")
            first = image.address(e.raw[0x14:0x18])
            if first == self.partition.deleted or not e.deleteable:
                raise CfsWriteError(errno.EACCES, e.name.decode("latin-1"))
            sub = Folder(image, self.partition, first)
            sectors = []
            for n, data in sub._sectors():
                if any(data[o + 0x18] & 0x80 for o in range(0, SECTOR, 32)):
                    raise CfsWriteError(errno.ENOTEMPTY, e.name.decode("latin-1"))
                sectors.append(n)
            self._remove_entry(e.index)
            for n in sectors:
                image.free_sector(self.partition, n)
            image.flush()


    # --- IDEDOS's own commands: R, L, EH, R-H, links ---------------------------

    def _entry_sector(self, index):
        """The entry an index names and a writable copy of its sector."""
        e = self._find(index)
        if e is None:
            raise CfsWriteError(errno.ENOENT, "file")
        return e, bytearray(self.image.sector(index[0]))

    def _ancestors(self):
        """The first sectors of this folder and the folders above it (from the
        labels' parent addresses), to keep a folder from moving into itself."""
        seen = []
        n = self.first
        while n is not None and n not in seen and len(seen) < 256:
            seen.append(n)
            label = self.image.sector(n)
            if label[0x18] & 7 != FTYPE_DIR:
                break
            parent = self.image.address(label[0x14:0x18])
            if parent == n:
                break
            n = parent
        return seen

    def rename(self, index, dest, name, ftype=None):
        """R: renames an entry, or moves it into dest (a folder of the same
        partition), as name (cut to 16 characters) and, for a file, ftype (None:
        its own). The name and type must be free in dest (EEXIST); only a file can
        change its type (EINVAL); a folder can't go into itself (ELOOP).

        A move writes the entry into dest not closed first (a folder's as a
        deleted entry), then removes the old one, then closes the new one, as
        IDEDOS does: a cut-short move never loses the entry. A moved folder's
        label gets its new parent."""
        image = self.image
        with image.lock:
            self._check_writable()
            dest._check_writable()
            if dest.partition is not self.partition:
                raise CfsWriteError(errno.EXDEV, "another partition")
            e, raw = self._entry_sector(index)
            name = bytes(name)[:16]
            if ftype is None or ftype == e.type_name:
                ftype = e.type_name
            elif e.ftype != FTYPE_FILE:
                raise CfsWriteError(errno.EINVAL, "only a file changes its type")
            if e.ftype == FTYPE_FILE:
                checked = file_name_type(name, ftype)
                if checked is None:
                    raise CfsWriteError(errno.EINVAL, "name")
                name, ftype = checked
            elif file_name_type(name, b"PRG") is None:
                raise CfsWriteError(errno.EINVAL, "name")
            found, free, count, last = dest._scan(name, ftype)
            if found is not None:
                raise CfsWriteError(errno.EEXIST, name.decode("latin-1"))
            first = image.address(e.raw[0x14:0x18])
            if e.is_dir and first in dest._ancestors():
                raise CfsWriteError(errno.ELOOP, "a folder into itself")
            entry = bytearray(e.raw)
            entry[:16] = name.ljust(16, b"\0")
            if e.ftype == FTYPE_FILE:
                entry[0x19:0x1C] = ftype.ljust(3, b"\0")
            if dest.first == self.first:  # a rename in place
                n, off = index
                raw[off:off + 16] = entry[:16]
                raw[off + 0x19:off + 0x1C] = entry[0x19:0x1C]
                image.write_sector(n, raw)
                image.flush()
                return
            at = dest._new_entry(free, count, last)
            attr = entry[0x18]
            dest._put_entry(at, entry, (attr & 0x78) | FTYPE_DEL if e.is_dir else attr & 0x7F)
            image.flush()
            self._remove_entry(index)
            image.flush()
            dest._put_entry(at, entry, attr)
            if e.is_dir and first is not None:
                label = bytearray(image.sector(first))
                label[0x14:0x18] = image.offset_to(dest.first)
                image.write_sector(first, label)
            image.flush()

    def _put_entry(self, at, entry, attr):
        """Writes a 32-byte entry at (sector, offset) with attribute attr, keeping
        the slot's slice bits (5-4 of byte $14: the folder chain)."""
        n, off = at
        raw = bytearray(self.image.sector(n))
        slices = raw[off + 0x14] & 0x30
        raw[off:off + 32] = entry
        raw[off + 0x14] = (entry[0x14] & 0xCF) | slices
        raw[off + 0x18] = attr
        self.image.write_sector(n, raw)

    def toggle_lock(self, index):
        """L: toggles an entry's writable and deletable flags."""
        with self.image.lock:
            self._check_writable()
            e, raw = self._entry_sector(index)
            raw[index[1] + 0x18] ^= LOCK_BITS
            self.image.write_sector(index[0], raw)
            self.image.flush()

    def toggle_hidden(self, index):
        """EH: toggles an entry's hidden flag (bit 7 of byte $14)."""
        with self.image.lock:
            self._check_writable()
            e, raw = self._entry_sector(index)
            raw[index[1] + 0x14] ^= 0x80
            self.image.write_sector(index[0], raw)
            self.image.flush()

    def set_header(self, header):
        """R-H: the folder's header, its label's name (cut to 16, padded with
        spaces, as IDEDOS writes it)."""
        with self.image.lock:
            self._check_writable()
            self.label = None
            for _ in self.all_entries():
                pass
            if self.label is None:
                raise CfsWriteError(errno.ENOENT, "the folder's label")
            n, off = self.label.index
            raw = bytearray(self.image.sector(n))
            raw[off:off + 16] = bytes(header)[:16].ljust(16, b" ")
            self.image.write_sector(n, raw)
            self.image.flush()
            self.label = None

    def read_link(self, index):
        """A link's path (a file of type LNK): its size in bytes of one raw sector."""
        e = self._find(index)
        if e is None or e.ftype != FTYPE_LNK:
            raise CfsError("not a link")
        n = self.image.address(e.raw[0x14:0x18])
        if n is None:
            return b""
        return bytes(self.image.sector(n)[:min(e.size, LINK_MAX)])

    def write_link(self, name, target, replace=False):
        """A link named name to target (",J,W"); replace: an existing link of that
        name gets the new path (",J,W" with @). The path's sector is written before
        the entry that points to it."""
        image = self.image
        with image.lock:
            self._check_writable()
            name = bytes(name)
            if file_name_type(name, b"PRG") is None:
                raise CfsWriteError(errno.EINVAL, "name")
            target = bytes(target)[:LINK_MAX]
            found, free, count, last = self._scan(name, b"LNK")
            if found is not None:
                if not replace:
                    raise CfsWriteError(errno.EEXIST, name.decode("latin-1"))
                if not found.writeable:  # locked: WRITE PROTECT ON
                    raise CfsWriteError(errno.EROFS, name.decode("latin-1"))
                n = image.address(found.raw[0x14:0x18])
                image.write_sector(n, target.ljust(SECTOR, b"\0"))
                fn, off = found.index
                raw = bytearray(image.sector(fn))
                raw[off + 0x10:off + 0x14] = len(target).to_bytes(4, "little")
                raw[off + 0x1C:off + 0x20] = encode_time()
                image.write_sector(fn, raw)
                image.flush()
                return
            at = self._new_entry(free, count, last)
            n = image.allocate(self.partition, at[0], True)
            image.write_sector(n, target.ljust(SECTOR, b"\0"))
            self._write_entry(at, name, b"LNK", n, 0xFC)
            fn, off = at
            raw = bytearray(image.sector(fn))
            raw[off + 0x10:off + 0x14] = len(target).to_bytes(4, "little")
            image.write_sector(fn, raw)
            image.flush()


class File:
    """A file's data, read through its tree (read_tree_search, cfs011_read)."""

    def __init__(self, image, entry):
        self.image = image
        self.size = entry.size
        self.root = image.address(entry.raw[0x14:0x18])
        self._node = (None, None)  # (64 KB chunk number, its tree node)
        self._fh = None  # the image file, open while the file is read

    def close(self):
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    def _node_of(self, chunk):
        if self._node[0] == chunk:
            return self._node[1]
        m, path, level = chunk, 0, 0
        while m:
            m -= 1
            for _ in range(3):
                path = (path << 1) | (m & 1)
                m >>= 1
            level += 1
        node = self.root
        while level and node is not None:
            data = self.image.sector(node)
            node = self.image.address(_slices(data, (path & 7) * 64, 4))
            path >>= 3
            level -= 1
        self._node = (chunk, node)
        return node

    def where(self, index):
        """The disk sector holding the file's sector index, or None for a hole."""
        node = self._node_of(index >> 7)
        if node is None:
            return None
        tree = self.image.sector(node)
        p = (index & 127) * 4
        return self.image.address(tree[p:p + 4])

    def sector(self, index):
        """The 512 bytes of the file at sector index (zeros for a hole)."""
        where = self.where(index)
        if where is None:
            return bytes(SECTOR)
        data = self.image.read_raw(where) if self._fh is None else None
        if data is None:
            if self._fh is None:
                # unbuffered: a buffered reader could serve a sector written since
                self._fh = open(self.image.path, "rb", buffering=0)
            self._fh.seek((where - self.image.skew) * SECTOR)
            data = self._fh.read(SECTOR).ljust(SECTOR, b"\0")
        return data[0::4] + data[1::4] + data[2::4] + data[3::4]

    def read_all(self):
        out = bytearray()
        try:
            for i in range((self.size + SECTOR - 1) // SECTOR):
                out += self.sector(i)
        finally:
            self.close()
        return bytes(out[:self.size])


def _rev3(d):
    return ((d & 1) << 2) | (d & 2) | (d >> 2)


class WriteFile(File):
    """A file open for writing (cfs011_write, ftruncate). Data sectors go from the
    last one written on (fusecfs file->lastblock, at first the tree root), new
    tree nodes near the folder entry; a data sector is written before the tree
    points to it, so a crash can leave lost sectors but nothing used and free."""

    def __init__(self, image, partition, entry):
        File.__init__(self, image, entry)
        self.partition = partition
        self.entry_at = entry.index
        self.last_block = self.root
        self.changed = False

    def mark_open(self):
        """Clears the entry's closed bit while the file is being written."""
        n, off = self.entry_at
        raw = bytearray(self.image.sector(n))
        raw[off + 0x18] &= 0x7F
        self.image.write_sector(n, raw)
        self.image.flush()

    def _tree_node(self, chunk):
        """The tree node of a 64 KB chunk, made (with the nodes above it) when missing."""
        m, path, level = chunk, 0, 0
        while m:
            m -= 1
            for _ in range(3):
                path = (path << 1) | (m & 1)
                m >>= 1
            level += 1
        node = self.root
        while level:
            raw = bytearray(self.image.sector(node))
            at = (path & 7) * 64
            child = self.image.address(_slices(raw, at, 4))
            if child is None:
                child = self.image.new_empty(self.partition, self.entry_at[0])
                _set_slices(raw, at, 4, self.image.offset_to(child))
                self.image.write_sector(node, raw)
            node = child
            path >>= 3
            level -= 1
        self._node = (None, None)
        return node

    def write(self, pos, data):
        """Writes data at byte pos, allocating sectors as needed."""
        image = self.image
        data = memoryview(bytes(data))
        with image.lock:
            while len(data):
                index, skip = divmod(pos, SECTOR)
                n = min(len(data), SECTOR - skip)
                node = self._tree_node(index >> 7)
                tree = bytearray(image.sector(node))
                p = (index & 127) * 4
                where = image.address(tree[p:p + 4])
                if where is None:
                    where = image.allocate(self.partition, self.last_block, True)
                    old = bytes(SECTOR)
                else:
                    old = self.sector(index) if n < SECTOR else bytes(SECTOR)
                new = old[:skip] + bytes(data[:n]) + old[skip + n:]
                stored = bytearray(SECTOR)
                for j in range(4):
                    stored[j::4] = new[j * 128:(j + 1) * 128]
                image.write_sector(where, stored)
                if image.address(tree[p:p + 4]) is None:
                    image.insert_address(tree, p, where)
                    image.write_sector(node, tree)
                self.last_block = where
                pos += n
                data = data[n:]
                self.size = max(self.size, pos)  # so far: a full disk stops it here
                self.changed = True
            image.flush()

    @staticmethod
    def free_tree(image, partition, node, chunk, keep, chunks, seen):
        """Frees the data sectors from file sector keep on, and the tree nodes of
        chunks from chunks on, below node (the node of chunk). A child at slot d
        of chunk c holds chunk 8c + rev3(d) + 1 (read_tree_search backwards)."""
        if node in seen or len(seen) > 1 << 20:
            return
        seen.add(node)
        raw = bytearray(image.sector(node))
        changed = False
        frees = []
        for i in range(128):
            if chunk * 128 + i >= keep:
                where = image.address(raw[i * 4:i * 4 + 4])
                if where is not None:
                    image.insert_address(raw, i * 4, None)
                    frees.append(where)
                    changed = True
        below = []
        for d in range(8):
            child = image.address(_slices(raw, d * 64, 4))
            if child is None:
                continue
            c = chunk * 8 + _rev3(d) + 1
            if c >= chunks:
                _set_slices(raw, d * 64, 4, None)
                changed = True
                below.append((child, c, True))
            else:
                below.append((child, c, False))
        if changed:
            image.write_sector(node, raw)
        for where in frees:
            image.free_sector(partition, where)
        for child, c, drop in below:
            WriteFile.free_tree(image, partition, child, c, keep, chunks, seen)
            if drop:
                image.free_sector(partition, child)

    def truncate(self, size):
        """ftruncate(): a shorter file frees what is past its end; a longer one
        reads as zeros up to size (a hole, as CFS allows)."""
        image = self.image
        with image.lock:
            if size < self.size:
                keep = (size + SECTOR - 1) // SECTOR
                self.free_tree(image, self.partition, self.root, 0, keep,
                               max(1, (keep + 127) // 128), set())
                if size % SECTOR:
                    where = self.where(size // SECTOR)
                    if where is not None:
                        old = self.sector(size // SECTOR)
                        new = old[:size % SECTOR] + bytes(SECTOR - size % SECTOR)
                        stored = bytearray(SECTOR)
                        for j in range(4):
                            stored[j::4] = new[j * 128:(j + 1) * 128]
                        image.write_sector(where, stored)
                self._node = (None, None)
            self.size = size
            self.changed = True
            image.flush()

    def close(self):
        """Writes the size, the date and the closed bit into the entry."""
        image = self.image
        with image.lock:
            if self.entry_at is not None:
                n, off = self.entry_at
                raw = bytearray(image.sector(n))
                raw[off + 0x10:off + 0x14] = self.size.to_bytes(4, "little")
                raw[off + 0x18] |= 0x80
                if self.changed:
                    raw[off + 0x1C:off + 0x20] = encode_time()
                image.write_sector(n, raw)
                image.flush()
                self.entry_at = None
        File.close(self)


def walk(folder, depth=0, out=sys.stdout):
    for e in folder.entries():
        flags = ("H" if e.hidden else " ") + ("<" if e.locked else " ")
        print("%s%-16s %-3s %10d %s %s" % ("  " * depth, e.name.decode("latin-1"),
                                           e.type_name.decode("latin-1"), e.size, flags,
                                           time.strftime("%Y-%m-%d %H:%M:%S",
                                                         time.localtime(e.mtime))
                                           if e.mtime else ""), file=out)
        if e.is_dir and not e.hidden:
            sub = folder.child(e.index)
            if sub is not None and depth < 16:
                walk(sub, depth + 1, out)


USAGE = """usage: cfs_image.py IMAGE.hdd

Lists every partition and folder of an IDE64 CFS disk image: name, type,
size, H for hidden, < for locked, and the date. cfs_fsck.py checks and
repairs an image."""


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv in (["-h"], ["--help"]):
        print(USAGE)
        return 0
    if len(argv) != 1 or argv[0].startswith("-"):
        print(USAGE, file=sys.stderr)
        return 2
    image = Image(argv[0])
    for p in image.partitions:
        print("partition %d %r, sectors %d-%d, %d blocks free" % (
            p.number + 1, p.name.decode("latin-1"), p.start, p.end, image.blocks_free(p)))
        walk(Folder(image, p, p.root), 1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
