# SPDX-License-Identifier: GPL-2.0-or-later
"""Commodore disk images (.d64, .d71, .d81), read-only, for the PCLink server.

Reads what a drive would show: the disk name and ID, the directory with
types, lock and splat flags and block counts, the blocks free from the BAM,
and the contents of a file by following its track/sector chain. The image
is read whole into memory once (a D81 is 800 KB).

Layouts:
- D64: 35 tracks (174848 bytes), 40 (196608) or 42, each optionally followed
  by one error byte per sector. Tracks 1-17 have 21 sectors, 18-24 19,
  25-30 18, 31 and up 17. BAM and header at 18/0, directory from 18/1 (as
  the drive does: not from the link in 18/0).
- D71: two D64 sides (tracks 36-70 repeat the zones); the second side's BAM
  counts are at 18/0 offsets 0xDD-0xFF, its bitmaps at 53/0.
- D81: 80 tracks of 40 sectors. Header at 40/0, BAM at 40/1 and 40/2,
  directory from 40/3.

Nothing here writes; images are opened read-only.
"""

import os

SECTOR = 256

TYPE_NAMES = {0: b"DEL", 1: b"SEQ", 2: b"PRG", 3: b"USR", 4: b"REL", 5: b"CBM", 6: b"DIR"}

D64_SIZES = {174848: (35, False), 175531: (35, True), 196608: (40, False), 197376: (40, True),
             205312: (42, False), 206114: (42, True)}
D71_SIZES = {349696: (70, False), 351062: (70, True)}
D81_SIZES = {819200: (80, False), 822400: (80, True)}

EXTENSIONS = {".d64": "d64", ".d71": "d71", ".d81": "d81"}


class ImageError(Exception):
    pass


def kind_of(name):
    """'d64', 'd71', 'd81' or None, by the file name's extension."""
    if isinstance(name, bytes):
        name = os.fsdecode(name)
    return EXTENSIONS.get(os.path.splitext(name)[1].lower())


def valid_size(kind, size):
    """True when an image of this kind can be this many bytes."""
    return size in {"d64": D64_SIZES, "d71": D71_SIZES, "d81": D81_SIZES}.get(kind, ())


def _zone_sectors(track, d71=False):
    """Sectors on a 1541 track (1-based). On a D71, tracks 36-70 are the second
    side and repeat the zones; on a 40- or 42-track D64 they stay at 17."""
    if d71 and 35 < track <= 70:
        track -= 35
    if track <= 17:
        return 21
    if track <= 24:
        return 19
    if track <= 30:
        return 18
    return 17


class Entry:
    """One directory entry, as the drive shows it."""

    __slots__ = ("name", "type_code", "closed", "locked", "track", "sector", "blocks", "index")

    def __init__(self, raw, index):
        t = raw[2]
        self.type_code = t & 0x07
        self.closed = bool(t & 0x80)
        self.locked = bool(t & 0x40)
        self.track = raw[3]
        self.sector = raw[4]
        self.name = bytes(raw[5:21]).rstrip(b"\xa0")
        self.blocks = raw[30] | raw[31] << 8
        self.index = index

    @property
    def type_name(self):
        return TYPE_NAMES.get(self.type_code, b"???")

    def __repr__(self):
        return "Entry(%r %s%s%s %d blocks)" % (self.name, "" if self.closed else "*",
                                               self.type_name.decode(), "<" if self.locked else "",
                                               self.blocks)


class Image:
    """A disk image in memory."""

    def __init__(self, data, kind):
        self.data = data
        self.kind = kind
        size = len(data)
        table = {"d64": D64_SIZES, "d71": D71_SIZES, "d81": D81_SIZES}[kind]
        if size not in table:
            raise ImageError("a %s image can't be %d bytes" % (kind.upper(), size))
        self.tracks, errors = table[size]
        self.offsets = []
        pos = 0
        for t in range(1, self.tracks + 1):
            self.offsets.append(pos)
            pos += self.sectors_on(t) * SECTOR
        if pos + (pos // SECTOR if errors else 0) != size:
            raise ImageError("layout of %d sectors doesn't fit %d bytes" % (pos // SECTOR, size))
        if kind == "d81":
            # The 1581 follows the header's link; a broken one falls back to 40/3.
            self.header = (40, 0)
            t, s = self.block(40, 0)[0:2]
            self.dir_start = (t, s) if self.valid(t, s) else (40, 3)
        else:
            # The 1541 and 1571 always start at 18/1, whatever 18/0's link says
            # (many disks use those bytes for something else).
            self.header = (18, 0)
            self.dir_start = (18, 1)

    @classmethod
    def open(cls, path):
        kind = kind_of(path)
        if kind is None:
            raise ImageError("not a disk image name: %s" % path)
        with open(path, "rb") as f:
            data = f.read(1024 * 1024)
        return cls(data, kind)

    def sectors_on(self, track):
        return 40 if self.kind == "d81" else _zone_sectors(track, self.kind == "d71")

    def valid(self, track, sector):
        return 1 <= track <= self.tracks and 0 <= sector < self.sectors_on(track)

    def block(self, track, sector):
        if not self.valid(track, sector):
            raise ImageError("no block %d/%d" % (track, sector))
        pos = self.offsets[track - 1] + sector * SECTOR
        return self.data[pos:pos + SECTOR]

    # --- the header -----------------------------------------------------------

    def disk_name(self):
        b = self.block(*self.header)
        raw = b[0x04:0x14] if self.kind == "d81" else b[0x90:0xa0]
        return bytes(raw).rstrip(b"\xa0")

    def disk_id(self):
        """The five bytes after the name in a listing: ID, shifted space, DOS type."""
        b = self.block(*self.header)
        return bytes(b[0x16:0x1b] if self.kind == "d81" else b[0xa2:0xa7])

    def blocks_free(self):
        if self.kind == "d81":
            free = 0
            for bam_sector, first in ((1, 1), (2, 41)):
                b = self.block(40, bam_sector)
                for i in range(40):
                    if first + i != 40:
                        free += b[0x10 + 6 * i]
            return free
        b = self.block(18, 0)
        free = sum(b[4 + 4 * (t - 1)] for t in range(1, 36) if t != 18)
        if self.kind == "d71":
            free += sum(b[0xdd + (t - 36)] for t in range(36, 71) if t != 53)
        return free

    # --- the directory ----------------------------------------------------------

    def _dir_blocks(self):
        t, s = self.dir_start
        seen = set()
        while t and (t, s) not in seen and self.valid(t, s):
            seen.add((t, s))
            b = self.block(t, s)
            yield b
            t, s = b[0], b[1]

    def entries(self):
        """The entries a drive lists: every slot whose type byte is not 0."""
        out = []
        index = 0
        for b in self._dir_blocks():
            for i in range(8):
                raw = b[i * 32:(i + 1) * 32]
                if raw[2]:
                    out.append(Entry(raw, index))
                index += 1
        return out

    # --- files -------------------------------------------------------------------

    def read_file(self, entry):
        """The bytes of a file, by its chain (a REL file's records, a CBM partition's
        sectors are not followed: those read as empty)."""
        if entry.type_code in (4, 5, 6) or not entry.track:
            return b""
        out = bytearray()
        t, s = entry.track, entry.sector
        seen = set()
        while self.valid(t, s) and (t, s) not in seen:
            seen.add((t, s))
            b = self.block(t, s)
            if b[0] == 0:
                # byte 1 is the index of the last data byte; below 2 it can't be,
                # and the sector is read whole (VICE does the same)
                out += b[2:b[1] + 1] if b[1] >= 2 else b[2:]
                break
            out += b[2:]
            t, s = b[0], b[1]
        return bytes(out)
