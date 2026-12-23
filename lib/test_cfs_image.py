#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for cfs_image.py (IDE64 CFS 0.11 images) and .hdd folders over PCLink.

The images are built here by CfsBuilder, written apart from the reader: folder
links are spread the way fusecfs's set_dir_next() writes them, and data tree
paths follow the order seen on a disk IDEDOS wrote (the root's 128 sectors,
then its children in the slot order 0, 4, 2, 6, 1, 5, 3, 7, then theirs in
heap order). With CFS_IMAGE set to a real .hdd, that image is walked and
every file read too.

    python test_cfs_image.py
"""

import contextlib
import errno
import hashlib
import io
import os
import sys
import tempfile
import threading
import time
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import cfs_fsck  # noqa: E402
import cfs_image  # noqa: E402
import pclink  # noqa: E402
from test_pclink import Listener, remove_tree, single_partitions  # noqa: E402
from test_pclink_images import Server, listing, loaded  # noqa: E402

SECTOR = 512
CHUNK = 128  # data sectors per tree node


def read(path):
    with open(path, "rb") as f:
        return f.read()


def rev3(n):
    return ((n & 1) << 2) | (n & 2) | ((n >> 2) & 1)


def chunk_path(c):
    """The slots from the root to the tree node holding 64 KB chunk c."""
    if c == 0:
        return []
    level, first = 1, 1
    while c >= first + 8 ** level:
        first += 8 ** level
        level += 1
    m = c - first
    return [rev3((m >> 3 * (level - 1 - k)) & 7) for k in range(level)]


def pattern(n, seed):
    return bytes((i * 7 + seed + (i >> 9)) & 0xFF for i in range(n))


def pack_time(y, mo, d, h, mi, s):
    return bytes(((mo << 4) & 0xC0 | s, (mo << 6) & 0xC0 | mi,
                  ((h << 3) & 0xC0) | (y - 1980), ((h << 5) & 0xE0) | d))


class CfsBuilder:
    """A CFS 0.11 disk in memory, LBA or cylinder/head/sector addressed."""

    def __init__(self, sectors=4096, chs=None):
        self.total = sectors
        self.chs = chs  # (heads, sectors per track)
        self.disk = bytearray(sectors * SECTOR)
        self.disk[8:24] = b"C64 CFS V 0.11B "
        self.disk[0x20:0x30] = b"IDEDOS DISKLABEL"
        last = sectors - 1
        if chs:
            heads, spt = chs
            cyl = last // spt // heads
            self.disk[4:8] = bytes((heads - 1, cyl >> 8, cyl & 0xFF, spt))
        else:
            self.disk[4:8] = self.addr(sectors)  # the number of sectors
        # a PC partition record: one partition of type $CF (IDE64 CFS) from sector 1
        # to the end, as on every disk IDEDOS formatted; without it IDEDOS reads the
        # disk but won't write to it
        mbr = bytes((0, 0, 2, 0, 0xCF, 0x0F, 0xFF, 0xFF)) + (1).to_bytes(4, "little") \
            + (sectors - 1).to_bytes(4, "little")
        self.disk[0x1BE:0x1CE] = mbr
        self.disk[0x1FE:0x200] = b"\x55\xaa"
        self.disk[0x18:0x1C] = self.addr(1)
        self.disk[0x1C:0x20] = self.addr(last)
        self.partitions = 0
        self.next_free = None
        self.part = None

    def addr(self, n):
        if self.chs:
            heads, spt = self.chs
            s = n % spt + 1
            t = n // spt
            return bytes((t % heads, (t // heads) >> 8, (t // heads) & 0xFF, s))
        return bytes((0x40 | (n >> 24) & 0x0F, (n >> 16) & 0xFF, (n >> 8) & 0xFF, n & 0xFF))

    def sector(self, n):
        return memoryview(self.disk)[n * SECTOR:(n + 1) * SECTOR]

    def add_partition(self, name, start, end, hidden=False):
        """Bitmaps at start and start+1, deleted files at +2, the root at +3."""
        entry = bytearray(32)
        entry[:len(name)] = name
        entry[0x10:0x14] = self.addr(start)
        entry[0x10] |= 0x80 | 0x10 | (0x20 if hidden else 0)
        entry[0x14:0x18] = self.addr(end)
        entry[0x14] |= 0x10
        entry[0x18:0x1C] = self.addr(start + 2)
        entry[0x1C:0x20] = self.addr(start + 3)
        for table in (1, self.total - 1):
            self.sector(table)[self.partitions * 32:(self.partitions + 1) * 32] = entry
        self.partitions += 1
        self.part = (start, end)
        # every data sector free, then the used ones taken
        for g in range(start, end, 4096):
            bm = self.sector(g)
            bm[:] = b"\xff" * SECTOR
            bm[0] = 0x3F
            for d in range(min(4094, end - g - 2), 4094):
                self._mark(g, d, used=True)
        self.next_free = start + 2
        self.used = 0
        self.take()  # deleted files
        self.take()  # root
        return start + 3, start + 2

    def _mark(self, group, d, used):
        bm = self.sector(group)
        if d < 6:
            byte, bit = 0, 5 - d
        else:
            byte, bit = 1 + (d - 6) // 8, 7 - (d - 6) % 8
        if used:
            bm[byte] &= ~(1 << bit) & 0xFF
        else:
            bm[byte] |= 1 << bit

    def take(self):
        start, end = self.part
        n = self.next_free
        while (n - start) % 4096 in (0, 1):
            n += 1
        assert n < end, "partition full"
        self.next_free = n + 1
        g = start + (n - start) // 4096 * 4096
        self._mark(g, n - g - 2, used=True)
        self.used += 1
        return n

    def entry(self, name, ftype, typ=b"", size=0, pointer=None, closed=True, hidden=False,
              locked=False, when=(2026, 7, 27, 20, 34, 9), record_length=0):
        e = bytearray(32)
        e[:len(name)] = name
        if ftype == cfs_image.FTYPE_REL:
            e[0x10:0x13] = size.to_bytes(3, "little")
            e[0x13] = record_length
        else:
            e[0x10:0x14] = size.to_bytes(4, "little")
        if pointer is not None:
            e[0x14:0x18] = self.addr(pointer)
        if hidden:
            e[0x14] |= 0x80
        attr = ftype | 0x20 | 0x08 | (0x80 if closed else 0)
        if not locked:
            attr |= 0x40 | 0x10
        e[0x18] = attr
        e[0x19:0x19 + len(typ)] = typ
        e[0x1C:0x20] = pack_time(*when) if when else bytes(4)
        return bytes(e)

    def directory(self, first, label, this, parent, entries, made_by_format=None):
        """Writes a folder starting at sector first: its label, then the entries,
        chained over as many sectors as they need. made_by_format: "root" or
        "deleted" for the two folders formatting makes; their labels look as on
        every real disk (bit 7 in $10 and $14, attributes $3B / $2B, no date)."""
        slots = [self.entry(label, cfs_image.FTYPE_DIR, b"DIR", closed=False)]
        slots[0] = slots[0][:0x10] + self.addr(this) + self.addr(parent) + slots[0][0x18:]
        if made_by_format:
            lab = bytearray(slots[0])
            lab[0x10] |= 0x80
            lab[0x14] |= 0x80
            lab[0x18] = 0x3B if made_by_format == "root" else 0x2B
            lab[0x1C:0x20] = bytes(4)
            slots[0] = bytes(lab)
        slots += entries
        sectors = [first]
        while len(sectors) * 16 < len(slots):
            sectors.append(self.take())
        for i, n in enumerate(sectors):
            buf = bytearray(SECTOR)
            for j, e in enumerate(slots[i * 16:(i + 1) * 16]):
                buf[j * 32:(j + 1) * 32] = e
            nxt = self.addr(sectors[i + 1]) if i + 1 < len(sectors) else bytes(4)
            self.set_dir_next(buf, nxt)
            self.sector(n)[:] = buf

    @staticmethod
    def set_dir_next(buf, nxt):
        """fusecfs set_dir_next(): from the last entry backwards, two bits each."""
        pos = SECTOR
        for j in range(4):
            c = nxt[j] << 4
            for _ in range(4):
                pos -= 0x20
                buf[pos + 0x14] = (buf[pos + 0x14] & ~0x30 & 0xFF) | (c & 0x30)
                c >>= 2

    @staticmethod
    def set_treelink(node, slot, link):
        """fusecfs set_treelink(): the same, over the 16 data pointers of a slot."""
        pos = slot * 64 + 64
        for j in range(4):
            c = link[j] << 4
            for _ in range(4):
                pos -= 4
                node[pos] = (node[pos] & ~0x30 & 0xFF) | (c & 0x30)
                c >>= 2

    def write_file(self, data, holes=()):
        """Stores data in a tree; the 64 KB chunks in holes get no sectors at all.
        Returns the tree root."""
        nodes = {(): self.take()}
        contents = {}  # node sector -> bytearray
        chunks = (len(data) + CHUNK * SECTOR - 1) // (CHUNK * SECTOR)
        for c in range(max(chunks, 1)):
            path = chunk_path(c)
            for k in range(1, len(path) + 1):
                prefix = tuple(path[:k])
                if prefix not in nodes:
                    nodes[prefix] = self.take()
                    parent = nodes[tuple(path[:k - 1])]
                    self.set_treelink(contents.setdefault(parent, bytearray(SECTOR)),
                                      path[k - 1], self.addr(nodes[prefix]))
            node = contents.setdefault(nodes[tuple(path)], bytearray(SECTOR))
            if c in holes:
                continue
            for i in range(CHUNK):
                at = (c * CHUNK + i) * SECTOR
                if at >= len(data):
                    break
                piece = data[at:at + SECTOR].ljust(SECTOR, b"\0")
                n = self.take()
                stored = bytearray(SECTOR)
                for j in range(4):  # byte k at (k >> 7) + ((k & 127) << 2)
                    stored[j::4] = piece[j * 128:(j + 1) * 128]
                self.sector(n)[:] = stored
                slices = node[i * 4] & 0x30
                node[i * 4:i * 4 + 4] = self.addr(n)
                node[i * 4] |= slices
        for n, content in contents.items():
            self.sector(n)[:] = content
        return nodes[()]

    def save(self, path):
        with open(path, "wb") as f:
            f.write(self.disk)


def demo_image(path, chs=None, holes=True):
    """GAMES: 20 files (two folder sectors), a subfolder, a big file (sparse with
    holes), a hidden file, a separator, a REL file and a link. The partition
    ends before the disk's last sector, which holds the backup partition table.
    Returns the contents and the free blocks."""
    total = 17 * 16 * 63 if chs else 16384  # CHS: every cylinder of (16, 63)
    b = CfsBuilder(total, chs)
    end = total - 1
    root, deleted = b.add_partition(b"GAMES", 64, end)
    contents = {}
    entries = [b.entry(b"%DELETED  FILES%", cfs_image.FTYPE_DIR, b"DIR", pointer=deleted,
                       hidden=True, locked=True)]
    for i in range(20):
        name = b"FILE%02d" % i
        contents[name] = pattern(100 + i * 997, i)
        entries.append(b.entry(name, cfs_image.FTYPE_FILE, b"PRG", len(contents[name]),
                               b.write_file(contents[name])))
    # 75 chunks of 64 KB: the root, 8 children, 64 grandchildren and two of the
    # third level; chunks 3-70 are holes, so only five chunks take sectors
    big = bytearray(75 * CHUNK * SECTOR - 1000)
    for c in (0, 1, 2, 71, 72, 73, 74) if holes else range(75):
        big[c * 65536:(c + 1) * 65536] = pattern(65536, c)[:len(big) - c * 65536]
    big = bytes(big[:75 * CHUNK * SECTOR - 1000])
    contents[b"BIG"] = big
    entries.append(b.entry(b"BIG", cfs_image.FTYPE_FILE, b"BIN", len(big),
                           b.write_file(big, holes=range(3, 71) if holes else ())))
    contents[b"SECRET"] = b"hidden"
    entries.append(b.entry(b"SECRET", cfs_image.FTYPE_FILE, b"SEQ", 6, b.write_file(b"hidden"),
                           hidden=True))
    locked = bytearray(b.entry(b"LOCKED", cfs_image.FTYPE_FILE, b"PRG", 3, b.write_file(b"abc"),
                               locked=True))
    locked[6:16] = b"\0RLDATA.SE"  # left over from an older name, as IDEDOS leaves it
    entries.append(bytes(locked))
    contents[b"LOCKED"] = b"abc"
    entries.append(b.entry(b"RECORDS", cfs_image.FTYPE_REL, b"REL", 512, b.write_file(bytes(512)),
                           record_length=64))
    link = b.take()
    b.sector(link)[:12] = b"SUB/INNER\0\0\0"
    entries.append(b.entry(b"SHORTCUT", cfs_image.FTYPE_LNK, b"LNK", 9, link))
    sub = b.take()
    entries.append(b.entry(b"SUB", cfs_image.FTYPE_DIR, b"DIR", pointer=sub))
    contents[b"INNER"] = pattern(3000, 99)
    b.directory(sub, b"SUB", sub, root,
                [b.entry(b"INNER", cfs_image.FTYPE_FILE, b"PRG", 3000,
                         b.write_file(contents[b"INNER"]))])
    old = b"deleted but kept" * 100  # its sectors stay in use
    b.directory(deleted, b"%DELETED  FILES%", deleted, root,
                [b.entry(b"OLD", cfs_image.FTYPE_FILE, b"PRG", len(old), b.write_file(old))],
                made_by_format="deleted")
    b.directory(root, b"GAMES DISK", root, root, entries, made_by_format="root")
    b.save(path)
    groups = (end - 64 + 4095) // 4096
    return contents, 2 * (end - 64 - 2 * groups - b.used)


class Reader(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cfs-")
        self.path = os.path.join(self.tmp, "games.hdd")

    def tearDown(self):
        remove_tree(self.tmp)

    def check_demo(self, chs=None):
        contents, free = demo_image(self.path, chs)
        image = cfs_image.Image(self.path)
        self.assertEqual([p.name for p in image.partitions], [b"GAMES"])
        root = image.root()
        self.assertIsInstance(root, cfs_image.Folder)
        self.assertEqual(root.disk_name(), b"GAMES DISK")
        self.assertEqual(root.blocks_free(), free)
        entries = list(root.entries())
        names = [e.name for e in entries]
        self.assertEqual(names[:3], [b"%DELETED  FILES%", b"FILE00", b"FILE01"])
        self.assertEqual(names[-6:], [b"BIG", b"SECRET", b"LOCKED", b"RECORDS", b"SHORTCUT",
                                      b"SUB"])
        by = {e.name: e for e in entries}
        self.assertTrue(by[b"SECRET"].hidden and by[b"%DELETED  FILES%"].hidden)
        self.assertFalse(by[b"FILE00"].hidden)
        self.assertTrue(by[b"LOCKED"].locked)
        self.assertFalse(by[b"FILE00"].locked)
        self.assertEqual(by[b"RECORDS"].size, 512)
        self.assertEqual(by[b"RECORDS"].record_length, 64)
        self.assertEqual(by[b"BIG"].type_name, b"BIN")
        self.assertEqual(time.localtime(by[b"FILE00"].mtime)[:6], (2026, 7, 27, 20, 34, 9))
        for name, content in contents.items():
            if name == b"INNER":
                continue
            self.assertEqual(root.open(by[name].index).read_all(), content, name)
        sub = root.child(by[b"SUB"].index)
        inner = list(sub.entries())
        self.assertEqual([e.name for e in inner], [b"INNER"])
        self.assertEqual(sub.disk_name(), b"SUB")
        self.assertEqual(sub.open(inner[0].index).read_all(), contents[b"INNER"])
        self.assertIsNone(root.child(by[b"FILE00"].index))
        for name in (b"RECORDS", b"SHORTCUT", b"SUB"):
            with self.assertRaises(cfs_image.CfsError, msg=name):
                root.open(by[name].index)

    def test_lba_disk(self):
        self.check_demo()

    def test_chs_disk(self):
        self.check_demo(chs=(16, 63))

    def test_tree_paths_match_fusecfs(self):
        # read_tree_search() in fusecfs, against the order seen on a real disk
        for c in range(1, 700):
            m, m2, level = c, 0, 0
            while m:
                m -= 1
                for _ in range(3):
                    m2 = (m2 << 1) | (m & 1)
                    m >>= 1
                level += 1
            slots = []
            for _ in range(level):
                slots.append(m2 & 7)
                m2 >>= 3
            self.assertEqual(slots, chunk_path(c), c)
        self.assertEqual([chunk_path(c)[0] for c in range(1, 9)], [0, 4, 2, 6, 1, 5, 3, 7])

    def test_partitions_become_folders(self):
        b = CfsBuilder(16384)
        roots = []
        for name, start, end in ((b"ONE", 64, 4096), (b"TWO", 4096, 12000), (b"", 12000, 16000)):
            root, deleted = b.add_partition(name, start, end)
            b.directory(deleted, b"%DELETED  FILES%", deleted, root, [])
            content = name * 100 or b"x"
            b.directory(root, b" " * 16, root, root,
                        [b.entry(b"F", cfs_image.FTYPE_FILE, b"PRG", len(content),
                                 b.write_file(content))])
            roots.append(content)
        b.save(self.path)
        top = cfs_image.Image(self.path).root()
        self.assertIsInstance(top, cfs_image.PartitionList)
        parts = list(top.entries())
        self.assertEqual([p.name for p in parts], [b"ONE", b"TWO", b"PARTITION 3"])
        for p, content in zip(parts, roots):
            self.assertTrue(p.is_dir)
            folder = top.child(p.index)
            # a blank label: the partition's name
            self.assertEqual(folder.disk_name(), b"" if p.name.startswith(b"PARTITION") else p.name)
            f = list(folder.entries())[0]
            self.assertEqual(folder.open(f.index).read_all(), content)

    def test_broken_chains_end(self):
        contents, _ = demo_image(self.path)
        image = cfs_image.Image(self.path)
        root = image.root()
        first = root.first
        # point the folder's second sector back at the first: a loop
        data = bytearray(image.sector(first))
        nxt = cfs_image._slices(data, 0x14, 32)
        second = image.address(nxt)
        raw = bytearray(read(self.path))
        sec = raw[second * SECTOR:(second + 1) * SECTOR]
        CfsBuilder.set_dir_next(sec, CfsBuilder(16).addr(first))
        raw[second * SECTOR:(second + 1) * SECTOR] = sec
        with open(self.path, "wb") as f:
            f.write(raw)
        names = [e.name for e in cfs_image.Image(self.path).root().entries()]
        self.assertEqual(len(names), len(set(names)))  # each sector once

    def test_partition_copy(self):
        # a copy of the PC partition only (dd of /dev/sdb1): no sector 0, read as
        # if it were there; the sector 0 made for it is the one the disk had
        contents, free = demo_image(self.path, holes=False)
        whole = read(self.path)
        copy = os.path.join(self.tmp, "part.hdd")
        with open(copy, "wb") as f:
            f.write(whole[SECTOR:])
        self.assertTrue(cfs_image.is_cfs_file(copy))
        image = cfs_image.Image(copy)
        self.assertEqual((image.skew, image.blocks_free(image.partitions[0])), (1, free))
        self.assertEqual(image.boot[:0x20], whole[:0x20])
        # the PC partition record: type $CF, from sector 1 to the end (its CHS end isn't used)
        self.assertEqual(image.boot[0x1C2], 0xCF)
        self.assertEqual(image.boot[0x1C6:0x1CE], whole[0x1C6:0x1CE])
        self.assertEqual(image.boot[0x1FE:SECTOR], whole[0x1FE:SECTOR])
        self.assertEqual(files(copy), files(self.path))
        with open(copy, "wb") as f:  # not a partition table: still no CFS disk
            f.write(bytes(SECTOR) + whole[SECTOR:])
        self.assertFalse(cfs_image.is_cfs_file(copy))
        with open(copy, "wb") as f:
            f.write(b"\x1f\x8b\x08" + bytes(1000))
        with self.assertRaisesRegex(cfs_image.CfsError, "gzip"):
            cfs_image.Image(copy)

    def test_not_cfs(self):
        with open(self.path, "wb") as f:
            f.write(bytes(4096))
        self.assertFalse(cfs_image.is_cfs_file(self.path))
        with self.assertRaises(cfs_image.CfsError):
            cfs_image.Image(self.path)

    @unittest.skipUnless(os.environ.get("CFS_IMAGE"), "set CFS_IMAGE to a real .hdd")
    def test_real_image(self):
        image = cfs_image.Image(os.environ["CFS_IMAGE"])
        count = 0

        def walk(folder, depth):
            nonlocal count
            for e in folder.entries():
                if e.is_dir and not e.hidden and depth < 16:
                    walk(folder.child(e.index), depth + 1)
                elif e.ftype == cfs_image.FTYPE_FILE:
                    folder.open(e.index).read_all()
                    count += 1
        for p in image.partitions:
            walk(cfs_image.Folder(image, p, p.root), 0)
        self.assertGreater(count, 0)
        # every address inside its partition, nothing shared, bitmaps right
        problems = [str(x) for x in cfs_fsck.Fsck(os.environ["CFS_IMAGE"]).run()
                    if x.level != "INFO"]
        self.assertEqual(problems, [])


class OverPCLink(unittest.TestCase):
    """IDEDOS (the scripted C64) going into a .hdd on the PC."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pclink-cfs-")
        self.root = os.path.join(self.tmp, "share")
        os.makedirs(self.root)
        self.contents, self.free = demo_image(os.path.join(self.root, "games.hdd"))
        with open(os.path.join(self.root, "notcfs.hdd"), "wb") as f:
            f.write(bytes(4096))
        self.listener = Listener()
        self.servers = []
        self.links = []

    def tearDown(self):
        for link in self.links:
            link.close()
        for s in self.servers:
            s.stop()
        self.listener.close()
        remove_tree(self.tmp)

    def connect(self, images=True, writes=False, writable=True):
        s = Server(single_partitions(self.root, writable), self.listener.port, images, writes)
        self.servers.append(s)
        link = self.listener.accept()
        self.links.append(link)
        return link

    @staticmethod
    def text(reply):
        return reply[1:1 + reply[0]]

    @staticmethod
    def names(lines):
        return [(t.split(b'"')[1], t.split(b'"')[2].strip()) for _, t in lines[1:-1]]

    def test_hdd_lists_as_folder_only_when_cfs(self):
        c = self.connect()
        names = dict(self.names(listing(c.load(0, b"$"))))
        self.assertEqual(names[b"GAMES.HDD"], b"DIR")
        self.assertEqual(names[b"NOTCFS"], b"HDD")
        c2 = self.connect(images=False)
        self.assertEqual(dict(self.names(listing(c2.load(0, b"$"))))[b"GAMES"], b"HDD")

    def test_cd_list_and_load(self):
        c = self.connect()
        self.assertEqual(self.text(c.status(b"CD:GAMES.HDD"))[:2], b"00")
        lines = listing(c.load(0, b"$"))
        self.assertTrue(lines[0][1].startswith(b'\x12"GAMES DISK      "'), lines[0][1])
        names = self.names(lines)
        # hidden entries are left out; the separator, REL and link are listed
        self.assertNotIn(b"SECRET", [n for n, _ in names])
        self.assertNotIn(b"%DELETED  FILES%", [n for n, _ in names])
        self.assertEqual(names[:2], [(b"FILE00", b"PRG"), (b"FILE01", b"PRG")])
        self.assertIn((b"SUB", b"DIR"), names)
        self.assertIn((b"RECORDS", b"REL"), names)
        self.assertIn((b"SHORTCUT", b"LNK"), names)
        self.assertEqual(lines[-1], (min(self.free, 65535), b"BLOCKS FREE.             "))
        for i in (0, 7, 19):
            name = b"FILE%02d" % i
            self.assertEqual(loaded(c.load(0, name)), self.contents[name], name)
        self.assertEqual(loaded(c.load(0, b"LOCKED")), b"abc")
        self.assertEqual(c.load(0, b"RECORDS,L")[0] & 0x80, 0x80)
        self.assertEqual(c.load(0, b"NOPE")[0], 0x80 | pclink.ER_FILE_NOT_FOUND)
        # a folder inside, and back out
        self.assertEqual(self.text(c.status(b"CD:SUB"))[:2], b"00")
        self.assertEqual(loaded(c.load(0, b"INNER")), self.contents[b"INNER"])
        self.assertTrue(listing(c.load(0, b"$"))[0][1].startswith(b'\x12"SUB             "'))
        c.status(b"CD:_")
        c.status(b"CD:_")
        self.assertIn((b"GAMES.HDD", b"DIR"), self.names(listing(c.load(0, b"$"))))

    def hdd(self):
        return os.path.join(self.root, "games.hdd")

    def clean(self):
        return [x.message for x in cfs_fsck.Fsck(self.hdd()).run() if x.level != "INFO"]

    def on_disk(self, name, folder=None):
        image = cfs_image.Image(self.hdd())
        root = image.root()
        if folder is not None:
            root = root.child([e for e in root.all_entries() if e.name == folder][0].index)
        for e in root.all_entries():
            if e.name == name:
                return e, root.open(e.index).read_all() if e.ftype == cfs_image.FTYPE_FILE else None
        return None, None

    def test_save_into_hdd(self):
        c = self.connect(writes=True)
        c.status(b"CD:GAMES.HDD")
        data = pattern(70000, 11)  # past 64 KB: a second tree node
        self.assertEqual(c.save(1, b"NEWONE", data)[:2], b"\x80W")
        self.assertEqual(c.save(1, b"SMALL", data[:5000])[:2], b"\x80W")
        self.assertEqual(loaded(c.load(0, b"SMALL")), data[:5000])  # loaded(): up to 64 KB
        e, got = self.on_disk(b"NEWONE")
        self.assertEqual((got, e.type_name, e.closed), (data, b"PRG", True))
        self.assertIn((b"NEWONE", b"PRG"), self.names(listing(c.load(0, b"$"))))
        # compat mode (the KERNAL's byte at a time), a SEQ file
        self.assertEqual(c.csave(1, b"NOTE,S,W", b"hello there")[:1], b"\x04")
        e, got = self.on_disk(b"NOTE")
        self.assertEqual((got, e.type_name), (b"hello there", b"SEQ"))
        # replacing, and an existing name without @
        self.assertEqual(c.save(1, b"@:FILE00", b"new contents")[:2], b"\x80W")
        self.assertEqual(self.on_disk(b"FILE00")[1], b"new contents")
        self.assertEqual(c.save(1, b"FILE01", b"x")[0], 0x80 | pclink.ER_FILE_EXISTS)
        # append (OPEN ...,A; on channel 1 every open is a SAVE)
        self.assertEqual(c.csave(2, b"NOTE,S,A", b", and more")[:1], b"\x04")
        self.assertEqual(self.on_disk(b"NOTE")[1], b"hello there, and more")
        self.assertEqual(self.clean(), [])

    def test_scratch_md_rd_in_hdd(self):
        c = self.connect(writes=True)
        c.status(b"CD:GAMES.HDD")
        self.assertEqual(self.text(c.status(b"S:FILE0*"))[:16], b"01, FILES SCRATC")
        self.assertIsNone(self.on_disk(b"FILE03")[0])
        self.assertIsNotNone(self.on_disk(b"FILE10")[0])
        self.assertEqual(self.text(c.status(b"MD:NEWDIR"))[:2], b"00")
        self.assertEqual(self.text(c.status(b"MD:NEWDIR"))[:2], b"63")
        self.assertEqual(self.text(c.status(b"CD:NEWDIR"))[:2], b"00")
        self.assertEqual(c.save(1, b"INSIDE", b"in the new folder")[:2], b"\x80W")
        c.status(b"CD:_")
        self.assertEqual(self.on_disk(b"INSIDE", b"NEWDIR")[1], b"in the new folder")
        # not empty: the folder stays (ideservd answers "01" then too, as for PC folders)
        c.status(b"RD:NEWDIR")
        self.assertIsNotNone(self.on_disk(b"NEWDIR")[0])
        c.status(b"S:NEWDIR/INSIDE")
        self.assertEqual(self.text(c.status(b"RD:NEWDIR"))[:2], b"01")
        self.assertIsNone(self.on_disk(b"NEWDIR")[0])
        self.assertEqual(self.text(c.status(b"S:LOCKED"))[:2], b"01")  # locked: not scratched
        self.assertIsNotNone(self.on_disk(b"LOCKED")[0])
        self.assertEqual(self.clean(), [])

    def test_idedos_commands_in_hdd(self):
        """R, L, EH, R-H and CR answer as IDEDOS does on its own disk (measured in
        VICE with IDEDOS 0.91 BETA 849)."""
        c = self.connect(writes=True)
        c.status(b"CD:GAMES.HDD")
        answers = [
            (b"R:RENAMED=FILE00", b"00"),
            (b"R:RENAMED=FILE01", b"63"),           # the name is taken
            (b"R:X=NOTHERE", b"62"),
            (b"R:X*=FILE01", b"33"),                # wildcards
            (b"R:SUB2,P=SUB", b"64"),               # only a file changes its type
            (b"R:FILE01,S=FILE01", b"00"),          # PRG to SEQ
            (b"R/SUB/:MOVED=FILE02", b"00"),        # into a folder
            (b"R:INNER2=/SUB/:INNER", b"00"),       # out of one
            (b"MD:A", b"00"),
            (b"MD/A/:B", b"00"),
            (b"R/A/B/:A2=A", b"39"),                # a folder into itself
            (b"L:FILE03", b"00"),
            (b"S:FILE03", b"01"),                   # locked: stays
            (b"L:A", b"00"),
            (b"MD/A/:C", b"26"),                    # a locked folder takes nothing
            (b"R/A/:F4=FILE04", b"26"),
            (b"L:A", b"00"),
            (b"EH:FILE05", b"00"),
            (b"R-H:NEW HEADER", b"00"),
            (b"W-1", b"00"),
            (b"MD:WP", b"26"),
            (b"R:F6=FILE06", b"26"),
            (b"W-0", b"00"),
            (b"MD:WP", b"00"),
        ]
        for cmd, want in answers:
            self.assertEqual(self.text(c.status(cmd))[:2], want, cmd)
        self.assertIsNone(self.on_disk(b"FILE00")[0])
        self.assertEqual(self.on_disk(b"RENAMED")[1], self.contents[b"FILE00"])
        self.assertEqual(self.on_disk(b"FILE01")[0].type_name, b"SEQ")
        self.assertEqual(self.on_disk(b"MOVED", b"SUB")[1], self.contents[b"FILE02"])
        self.assertIsNotNone(self.on_disk(b"INNER2")[0])
        self.assertFalse(self.on_disk(b"FILE03")[0].writeable)
        self.assertTrue(self.on_disk(b"FILE05")[0].hidden)
        names = self.names(listing(c.load(0, b"$")))
        self.assertNotIn(b"FILE05", [n for n, _ in names])
        self.assertTrue(listing(c.load(0, b"$"))[0][1].startswith(b'\x12"NEW HEADER      "'))
        # CR: SUB is the root now; // and _ stop there
        self.assertEqual(self.text(c.status(b"CR:SUB"))[:2], b"00")
        c.status(b"CD//")
        c.status(b"CD:_")
        self.assertIn((b"MOVED", b"PRG"), self.names(listing(c.load(0, b"$"))))
        self.assertEqual(self.clean(), [])

    def test_links_in_hdd(self):
        c = self.connect(writes=True)
        c.status(b"CD:GAMES.HDD")
        self.assertEqual(loaded(c.load(0, b"SHORTCUT,J")), b"SUB/INNER")
        self.assertEqual(loaded(c.load(0, b"SHORTCUT")),  # the link is followed
                         self.on_disk(b"INNER", b"SUB")[1])
        self.assertEqual(c.save(1, b"TOD,J", b"//SUB")[:2], b"\x80W")
        self.assertEqual(c.save(1, b"TOF,LNK", b"FILE08")[:2], b"\x80W")
        self.assertEqual(c.save(1, b"TOS,J", b"1//SUB/:INNER,PRG")[:2], b"\x80W")
        self.assertEqual(c.save(1, b"LOOP,J", b"LOOP")[:2], b"\x80W")
        self.assertEqual((self.on_disk(b"TOF")[0].type_name, self.on_disk(b"TOF")[0].size),
                         (b"LNK", 6))
        self.assertEqual(loaded(c.load(0, b"TOF")), self.contents[b"FILE08"])
        self.assertEqual(loaded(c.load(0, b"TOS")), self.on_disk(b"INNER", b"SUB")[1])
        self.assertEqual(c.load(0, b"LOOP")[0], 0x80 | pclink.ER_PATH_NOT_FOUND)
        self.assertEqual(c.save(1, b"@:TOF,J", b"FILE09")[:2], b"\x80W")
        self.assertEqual(loaded(c.load(0, b"TOF")), self.contents[b"FILE09"])
        self.assertEqual(self.text(c.status(b"CD:TOD"))[:2], b"00")
        self.assertIn((b"INNER", b"PRG"), self.names(listing(c.load(0, b"$"))))
        c.status(b"CD:_")
        self.assertEqual(self.text(c.status(b"S:TOF"))[:2], b"01")  # only the link goes
        self.assertIsNone(self.on_disk(b"TOF")[0])
        self.assertIsNotNone(self.on_disk(b"FILE09")[0])
        self.assertEqual(self.clean(), [])

    def test_hdd_stays_read_only_unless_allowed(self):
        before = read(self.hdd())
        for writes, writable in ((False, True), (True, False)):
            c = self.connect(writes=writes, writable=writable)
            c.status(b"CD:GAMES.HDD")
            self.assertEqual(c.save(1, b"NEWONE", b"x")[0], 0x80 | pclink.ER_WRITE_PROTECT_ON)
            self.assertEqual(self.text(c.status(b"MD:D"))[:2], b"26")
            c.status(b"S:FILE01")
            self.assertEqual(read(self.hdd()), before)

    def test_d64_stays_read_only(self):
        d64 = bytearray(174848)
        d64[0x16500:0x16502] = b"\x12\x01"  # track 18 sector 0: a BAM, an empty disk
        with open(os.path.join(self.root, "disk.d64"), "wb") as f:
            f.write(d64)
        c = self.connect(writes=True)
        c.status(b"CD:DISK.D64")
        self.assertEqual(c.save(1, b"NEWONE", b"x")[0], 0x80 | pclink.ER_WRITE_PROTECT_ON)

    def test_two_links_share_the_free_space(self):
        a = self.connect(writes=True)
        b = self.connect(writes=True)
        for c in (a, b):
            c.status(b"CD:GAMES.HDD")
        for i in range(6):
            c = (a, b)[i % 2]
            self.assertEqual(c.save(1, b"T%d" % i, pattern(3000, i))[:2], b"\x80W")
        for i in range(6):
            self.assertEqual(self.on_disk(b"T%d" % i)[1], pattern(3000, i))
        self.assertEqual(self.clean(), [])

    def test_a_link_waits_for_a_change_on_another(self):
        # link A is in the middle of a change (the file's date has moved on) when
        # link B looks into the same .hdd: B must wait and get A's image, not
        # read the disk anew (a second image would hand out the same free sectors)
        servers = [pclink.PCLinkServer(single_partitions(self.root, True), images=True,
                                       image_writes=True) for _ in range(2)]
        hdd = "games.hdd" if pclink.WINDOWS else b"games.hdd"
        part = servers[0].partitions.get(1)
        path = pclink.HostPath(part.root, [hdd])
        image = servers[0].image_at(part, path).image
        got = []

        def change():
            image.write_sector(0, image.sector(0))
            b = threading.Thread(target=lambda: got.append(
                servers[1].image_at(servers[1].partitions.get(1), path).image))
            b.start()
            time.sleep(0.3)
            self.assertEqual(got, [])  # B is waiting
            return b

        b = pclink._cfs_change(image, change)
        b.join(5)
        self.assertEqual(len(got), 1)
        self.assertIs(got[0], image)

    def test_path_into_a_subfolder(self):
        c = self.connect()
        self.assertEqual(loaded(c.load(0, b"/GAMES.HDD/SUB/INNER")), self.contents[b"INNER"])

    def test_raw_listing_keeps_flags(self):
        c = self.connect()
        c.status(b"CD:GAMES.HDD")
        body = loaded(c.load(2, b"$"))
        entries = {e[0:16].rstrip(b"\0"): e for e in
                   (body[i:i + 32] for i in range(33, len(body), 32)) if e[0]}
        f = entries[b"FILE01"]
        self.assertEqual(int.from_bytes(f[16:20], "little"), len(self.contents[b"FILE01"]))
        self.assertEqual(f[24] & (pclink.A_ANY | pclink.A_CLOSED), pclink.A_NORMAL | pclink.A_CLOSED)
        self.assertTrue(f[24] & pclink.A_DELETEABLE)
        self.assertFalse(entries[b"LOCKED"][24] & pclink.A_WRITEABLE)
        self.assertEqual(entries[b"SUB"][24] & pclink.A_ANY, pclink.A_DIR)
        self.assertTrue(entries[b"SECRET"][20])  # the hidden flag
        self.assertFalse(f[20])

    def test_big_file_through_the_tree(self):
        # beyond 64 KB a load needs several reads: read it as the server does
        server = pclink.PCLinkServer(single_partitions(self.root, True), images=True)
        part = server.partitions.get(1)
        names = [pclink._member_name(b"BIG", None)]
        hdd = "games.hdd" if pclink.WINDOWS else b"games.hdd"  # POSIX paths are bytes
        folder = server.image_at(part, pclink.HostPath(part.root, [hdd]))
        big = [e for e in folder.entries() if e.name == b"BIG"][0]
        names[0].index = big.index
        f = server.fs_open(part, pclink.HostPath(part.root, [hdd] + names), os.O_RDONLY)
        self.assertEqual(f.size, len(self.contents[b"BIG"]))
        for at in (0, 65536 - 10, 2 * 65536, 3 * 65536 + 5, 71 * 65536 - 3, f.size - 700):
            f.seek(at)
            self.assertEqual(f.read(1000), self.contents[b"BIG"][at:at + 1000], at)
        f.close()

    def test_free_blocks_counted_once(self):
        """A listing counts the usage bitmaps once, not again for every $."""
        reads = []
        sector = cfs_image.Image.sector

        def counting(image, n):
            reads.append(n)
            return sector(image, n)
        c = self.connect()
        c.status(b"CD:GAMES.HDD")
        cfs_image.Image.sector = counting
        try:
            listing(c.load(0, b"$"))
            first = list(reads)
            reads.clear()
            listing(c.load(0, b"$"))
        finally:
            cfs_image.Image.sector = sector
        self.assertIn(64, first)  # the first listing reads the bitmap
        self.assertNotIn(64, reads)  # the second one doesn't

    def test_nothing_can_be_written(self):
        c = self.connect()
        before = read(os.path.join(self.root, "games.hdd"))
        c.status(b"CD:GAMES.HDD")
        wp = 0x80 | pclink.ER_WRITE_PROTECT_ON
        self.assertEqual(c.save(1, b"NEW", b"x" * 300)[0], wp)
        self.assertEqual(c.save(1, b"@:FILE00", b"x" * 300)[0], wp)
        for cmd in (b"S:FILE00", b"MD:X", b"RD:SUB"):
            self.assertEqual(self.text(c.status(cmd))[:2], b"26", cmd)
        c.status(b"CD:SUB")
        self.assertEqual(c.save(1, b"NEW", b"x")[0], wp)
        c.status(b"CD:_")
        c.status(b"CD:_")
        c.status(b"RD:GAMES.HDD")
        self.assertEqual(read(os.path.join(self.root, "games.hdd")), before)


class Planting(unittest.TestCase):
    """A clean demo disk (no holes) to plant faults in, for the fsck and repair tests."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cfs-fsck-")
        self.path = os.path.join(self.tmp, "games.hdd")
        demo_image(self.path, holes=False)
        self.disk = bytearray(read(self.path))
        self.image = cfs_image.Image(self.path)
        self.root = self.image.root()
        self.by = {e.name: e for e in self.root.all_entries()}

    def tearDown(self):
        remove_tree(self.tmp)

    def fsck(self):
        with open(self.path, "wb") as f:
            f.write(self.disk)
        before = read(self.path)
        findings = cfs_fsck.Fsck(self.path).run()
        self.assertEqual(read(self.path), before)  # read-only
        return findings

    def kinds(self, findings, levels=("ERROR", "WARNING")):
        return sorted({x.kind for x in findings if x.level in levels})

    def tree_of(self, name):
        e = self.by[name]
        return self.image.address(e.raw[0x14:0x18])

    def data_of(self, name, i=0):
        f = self.root.open(self.by[name].index)
        return f.where(i)

    def set_pointer(self, sector, offset, target):
        at = sector * SECTOR + offset
        keep = self.disk[at] & 0x30
        self.disk[at:at + 4] = CfsBuilder(16).addr(target) if target is not None else bytes(4)
        self.disk[at] |= keep

    def set_free(self, n, free):
        g = 64 + (n - 64) // 4096 * 4096
        b = n - g
        at = g * SECTOR + (b >> 3)
        if free:
            self.disk[at] |= 128 >> (b & 7)
        else:
            self.disk[at] &= ~(128 >> (b & 7)) & 0xFF

    def entry_at(self, name):
        sector, off = self.by[name].index
        return sector * SECTOR + off

    def child_of(self, node, d):
        """Child d of a tree node, as the disk being planted has it."""
        return self.image.address(cfs_image._slices(self.disk[node * SECTOR:(node + 1) * SECTOR],
                                                    d * 64, 4))

    def set_child(self, node, d, target):
        buf = bytearray(self.disk[node * SECTOR:(node + 1) * SECTOR])
        cfs_image._set_slices(buf, d * 64, 4, CfsBuilder(16).addr(target))
        self.disk[node * SECTOR:(node + 1) * SECTOR] = buf


class Fsck(Planting):
    """cfs_fsck.py: a clean disk has no findings; each planted fault gives its own."""

    def test_clean_disk(self):
        findings = self.fsck()
        self.assertEqual([str(x) for x in findings], [])

    def test_real_disk_layouts_with_holes_are_notes(self):
        demo_image(self.path, holes=True)
        self.disk = bytearray(read(self.path))
        findings = self.fsck()
        self.assertEqual(self.kinds(findings), [])
        self.assertEqual(self.kinds(findings, ("INFO",)), ["holes"])

    def test_cross_linked(self):
        self.set_pointer(self.tree_of(b"FILE01"), 0, self.data_of(b"FILE00"))
        findings = self.fsck()
        self.assertEqual(self.kinds(findings), ["cross-linked", "lost"])
        msg = [str(x) for x in findings if x.kind == "cross-linked"][0]
        self.assertIn("/FILE00", msg)
        self.assertIn("/FILE01", msg)

    def test_used_but_marked_free(self):
        self.set_free(self.data_of(b"FILE00"), True)
        findings = self.fsck()
        self.assertEqual(self.kinds(findings), ["marked-free"])
        self.assertIn("/FILE00", str(findings[0]))
        self.assertEqual(findings[0].level, "ERROR")

    def test_lost_sectors(self):
        self.set_free(16000, False)
        self.set_free(16001, False)
        findings = self.fsck()
        self.assertEqual(self.kinds(findings), ["lost"])
        self.assertIn("2 sectors", str(findings[0]))
        self.assertIn("16000-16001", str(findings[0]))

    def test_free_bit_past_the_partition(self):
        self.set_free(16383, True)  # the backup partition table
        self.assertEqual(self.kinds(self.fsck()), ["past-partition"])

    def test_folder_chain_loop(self):
        root = self.root.first
        second = self.image.address(cfs_image._slices(self.image.sector(root), 0x14, 32))
        buf = self.disk[second * SECTOR:(second + 1) * SECTOR]
        CfsBuilder.set_dir_next(buf, CfsBuilder(16).addr(root))
        self.disk[second * SECTOR:(second + 1) * SECTOR] = buf
        self.assertEqual(self.kinds(self.fsck()), ["loop"])

    def test_address_outside_the_partition(self):
        self.set_pointer(self.tree_of(b"FILE02"), 0, 10)
        findings = self.fsck()
        self.assertEqual(self.kinds(findings), ["lost", "outside"])
        self.assertEqual(self.kinds(findings, ("INFO",)), ["holes"])

    def test_label_with_the_wrong_parent(self):
        sub = self.image.address(self.by[b"SUB"].raw[0x14:0x18])
        self.set_pointer(sub, 0x14, sub)
        findings = self.fsck()
        self.assertEqual(self.kinds(findings), ["label"])
        self.assertIn("/SUB/", str(findings[0]))

    def test_sectors_past_the_end_of_a_file(self):
        at = self.entry_at(b"FILE05")
        self.disk[at + 0x10:at + 0x14] = (1000).to_bytes(4, "little")
        findings = self.fsck()
        self.assertEqual(self.kinds(findings), ["past-end"])
        self.assertIn("8 sectors", str(findings[0]))

    def test_unknown_entry_type(self):
        at = self.entry_at(b"FILE03")
        self.disk[at + 0x18] = (self.disk[at + 0x18] & 0xF8) | 6
        self.assertEqual(self.kinds(self.fsck()), ["entry", "lost"])

    def test_closed_entry_of_type_0(self):
        # "DEL" lines as on 1541 disks: no real CFS disk has one, and IDEDOS's
        # CFSfsck calls a closed type-0 entry an unknown filetype
        at = self.entry_at(b"FILE08")
        self.disk[at + 0x18] &= 0xF8
        self.assertEqual(self.kinds(self.fsck()), ["entry", "lost"])

    def test_folder_reached_twice(self):
        at = self.entry_at(b"SHORTCUT")
        self.disk[at + 0x18] = (self.disk[at + 0x18] & 0xF8) | cfs_image.FTYPE_DIR
        sub = self.image.address(self.by[b"SUB"].raw[0x14:0x18])
        self.set_pointer(self.by[b"SHORTCUT"].index[0], self.by[b"SHORTCUT"].index[1] + 0x14, sub)
        self.assertEqual(self.kinds(self.fsck()), ["folder-twice", "lost"])

    def test_same_name_twice_only_with_the_same_type(self):
        at = self.entry_at(b"FILE04")
        self.disk[at:at + 16] = b"FILE03".ljust(16, b"\0")
        self.assertEqual(self.kinds(self.fsck()), ["same-name"])
        self.disk[at + 0x19:at + 0x1C] = b"SEQ"  # FILE03,SEQ beside FILE03,PRG: fine
        self.assertEqual(self.kinds(self.fsck()), [])

    def test_unclosed_file(self):
        at = self.entry_at(b"FILE06")
        self.disk[at + 0x18] &= 0x7F  # closed bit off, type kept: half written
        findings = self.fsck()
        self.assertEqual(self.kinds(findings), ["unclosed"])  # its sectors aren't "lost"
        self.assertIn("/FILE06,PRG", str(findings[0]))

    def test_bad_character_in_a_name(self):
        at = self.entry_at(b"FILE07")
        self.disk[at + 4] = ord("*")
        self.assertEqual(self.kinds(self.fsck()), ["name"])

    def test_no_partition_record(self):
        self.disk[0x1BE:0x200] = bytes(0x42)
        self.assertEqual(self.kinds(self.fsck()), ["no-cf-partition"])

    def test_partition_copy(self):
        with open(self.path, "wb") as f:
            f.write(self.disk[SECTOR:])
        self.assertEqual(cfs_fsck.Fsck(self.path).run(), [])  # no boot sector: nothing wrong
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cfs_fsck.main([self.path]), 0)
        self.assertIn("no boot sector", out.getvalue())

    def test_backup_table_differs(self):
        self.disk[16383 * SECTOR + 3] ^= 0x01  # a letter of the name in the backup
        findings = self.fsck()
        self.assertEqual(self.kinds(findings), [])
        self.assertEqual(self.kinds(findings, ("INFO",)), ["table"])

    def layout(self):
        with open(self.path, "wb") as f:
            f.write(self.disk)
        f = cfs_fsck.Fsck(self.path)
        f.run()
        return f.partitions[0]

    def test_layout(self):
        clean = self.layout()
        self.assertEqual(clean.folder_entries, 27 + 1 + 1)  # root, SUB, deleted files
        self.assertEqual(clean.folder_needed, 2 + 1 + 1)
        self.assertEqual(clean.folder_sectors, 2 + 1 + 1)
        # BIG fills the first two groups: a search from the start reads two full bitmaps
        self.assertEqual((clean.first_free_group, clean.full_groups), (2, 2))
        self.assertIn("reads 2 full bitmap sectors first", cfs_fsck.layout(clean))
        tree = self.tree_of(b"FILE05")
        a, b = self.data_of(b"FILE05", 2), self.data_of(b"FILE05", 5)
        self.set_pointer(tree, 2 * 4, b)  # 2 and 5 swapped: 0-1, 5, 3-4, 2, 6-: 5 pieces
        self.set_pointer(tree, 5 * 4, a)
        p = self.layout()
        self.assertEqual(p.in_pieces, clean.in_pieces + 1)
        self.assertEqual(p.pieces, clean.pieces + 5 - 1)

    def test_search_lengths(self):
        """How far a save's search goes from each folder (IDEDOS, measured in VICE)."""
        g = cfs_fsck.GROUP
        p = types.SimpleNamespace(start=100, data_free=[-1, -1, 3000, -1, 200], save_near=[
            ("/A/", 100 + 5),                # group 0 full, 1 full, 2 has space: 2 read
            ("/B/", 100 + 2 * g + 2500),     # free space after it in its own group
            ("/C/", 100 + 2 * g + 3500),     # its group's free space is before it: 3 full, 4
            ("/D/", 100 + 4 * g + 300),      # nothing after it at all
            ("/E/", 100 + 2 * g + 20)])      # before position 128: data starts at 128
        self.assertEqual(cfs_fsck.search_lengths(p),
                         [(2, "/A/"), (0, "/B/"), (2, "/C/"), (None, "/D/"), (0, "/E/")])
        text = cfs_fsck.layout(self.layout())
        self.assertIn("2 folders, half of them 0 or fewer, the most 0", text)

    def test_command_line(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cfs_fsck.main([self.path]), 0)
        self.assertIn("0 errors, 0 warnings", out.getvalue())
        self.set_free(self.data_of(b"FILE00"), True)
        with open(self.path, "wb") as f:
            f.write(self.disk)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cfs_fsck.main([self.path]), 1)
        self.assertIn("ERROR", out.getvalue())
        with open(self.path, "wb") as f:
            f.write(bytes(4096))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cfs_fsck.main([self.path]), 2)


def files(path):
    """Every file (type FILE) reached from the root folder: its path -> its bytes."""
    image = cfs_image.Image(path)
    out, seen = {}, set()

    def walk(folder, prefix):
        if folder.first in seen:
            return
        seen.add(folder.first)
        for e in folder.all_entries():
            name = prefix + e.name.decode("latin-1")
            if e.ftype == cfs_image.FTYPE_FILE:
                out[name] = folder.open(e.index).read_all()
            elif e.is_dir:
                sub = folder.child(e.index)
                if sub is not None:
                    walk(sub, name + "/")
    walk(image.root(), "/")
    image.close()
    return out


class Repair(Planting):
    """cfs_fsck.py --repair: each planted fault is mended, the disk then checks
    clean, every other file reads as on the clean disk, and a second repair finds
    nothing to do."""

    def setUp(self):
        Planting.setUp(self)
        self.clean = files(self.path)
        self.clean_free = self.image.blocks_free(self.image.partitions[0])

    def repair(self, changed=(), removed=()):
        """Repairs the planted disk; self.faulty is what the files read before it."""
        with open(self.path, "wb") as f:
            f.write(self.disk)
        self.faulty = files(self.path)
        r = cfs_fsck.Repair(self.path)
        findings = r.run()
        self.assertFalse(r.stuck)
        self.assertEqual([str(x) for x in findings if x.level != "INFO"], [])
        self.assertTrue(r.done)
        after = files(self.path)
        expected = dict(self.clean)
        for name in removed:
            self.assertNotIn(name, after)
            expected.pop(name)
        for name in changed:
            expected.pop(name)
        self.assertEqual({k: v for k, v in after.items() if k not in changed}, expected)
        f = cfs_fsck.Fsck(self.path)
        f.run()
        self.assertEqual(f.plan(), [])  # a second repair: nothing to do
        self.after = after
        return r

    def free_blocks(self):
        image = cfs_image.Image(self.path)
        return image.blocks_free(image.partitions[0])

    def test_clean_disk_is_left_alone(self):
        before = read(self.path)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cfs_fsck.main(["--repair", self.path]), 0)
        self.assertIn("nothing to repair", out.getvalue())
        self.assertEqual(read(self.path), before)
        self.assertFalse(os.path.exists(cfs_fsck.repaired_name(self.path)))

    def test_cross_linked(self):
        # FILE01's first sector is FILE00's: FILE00 keeps it, FILE01 gets a copy
        self.set_pointer(self.tree_of(b"FILE01"), 0, self.data_of(b"FILE00"))
        r = self.repair(changed=["/FILE01"])
        self.assertEqual(self.after["/FILE01"], self.faulty["/FILE01"])
        self.assertEqual([f.op for _, _, f in r.done], ["clone", "free"])
        self.assertEqual(self.free_blocks(), self.clean_free)

    def test_cross_linked_tree(self):
        # two files share a tree: the second gets a copy of the node, then of
        # each data sector, and its own old tree is freed
        at = self.entry_at(b"FILE01")
        self.disk[at + 0x14:at + 0x18] = self.by[b"FILE00"].raw[0x14:0x18]
        r = self.repair(changed=["/FILE01"])
        self.assertEqual(self.after["/FILE01"], self.faulty["/FILE01"])
        self.assertEqual([f.op for _, _, f in r.done], ["clone", "clone", "free"])

    def test_cross_linked_with_a_folder(self):
        # FILE01's first sector is the root folder's second sector: the folder
        # keeps it (the walk met FILE01 first), FILE01 gets a copy
        second = self.image.address(cfs_image._slices(self.image.sector(self.root.first), 0x14, 32))
        self.set_pointer(self.tree_of(b"FILE01"), 0, second)
        self.repair(changed=["/FILE01"])
        self.assertEqual(self.after["/FILE01"], self.faulty["/FILE01"])

    def test_used_but_marked_free(self):
        self.set_free(self.data_of(b"FILE00"), True)
        r = self.repair()
        self.assertEqual([f.op for _, _, f in r.done], ["use"])

    def test_lost_sectors(self):
        self.set_free(16000, False)
        self.set_free(16001, False)
        r = self.repair()
        self.assertEqual([f.op for _, _, f in r.done], ["free"])
        self.assertEqual(self.free_blocks(), self.clean_free)

    def test_free_bit_past_the_partition(self):
        self.set_free(16383, True)
        r = self.repair()
        self.assertEqual([f.op for _, _, f in r.done], ["past-partition"])

    def test_folder_chain_loop(self):
        root = self.root.first
        second = self.image.address(cfs_image._slices(self.image.sector(root), 0x14, 32))
        buf = self.disk[second * SECTOR:(second + 1) * SECTOR]
        CfsBuilder.set_dir_next(buf, CfsBuilder(16).addr(root))
        self.disk[second * SECTOR:(second + 1) * SECTOR] = buf
        r = self.repair()
        self.assertEqual([f.op for _, _, f in r.done], ["clear"])

    def test_tree_loop(self):
        # BIG's node of chunk 9 (child 0 of child 0 of the root) gets the root as
        # a child where it had none
        root = self.tree_of(b"BIG")
        node = self.child_of(self.child_of(root, 0), 0)
        self.assertIsNone(self.child_of(node, 7))
        self.set_child(node, 7, root)
        r = self.repair()
        self.assertEqual([f.op for _, _, f in r.done], ["clear"])

    def test_address_outside_the_partition(self):
        self.set_pointer(self.tree_of(b"FILE02"), 0, 10)
        self.repair(changed=["/FILE02"])
        data = self.after["/FILE02"]
        self.assertEqual(data[:SECTOR], bytes(SECTOR))  # a hole now
        self.assertEqual(data[SECTOR:], self.clean["/FILE02"][SECTOR:])
        self.assertEqual(self.free_blocks(), self.clean_free + 2)

    def test_label_with_the_wrong_parent(self):
        sub = self.image.address(self.by[b"SUB"].raw[0x14:0x18])
        self.set_pointer(sub, 0x14, sub)
        r = self.repair()
        self.assertEqual([f.op for _, _, f in r.done], ["label"])

    def test_sectors_past_the_end_of_a_file(self):
        at = self.entry_at(b"FILE05")
        self.disk[at + 0x10:at + 0x14] = (1000).to_bytes(4, "little")
        r = self.repair(changed=["/FILE05"])
        self.assertEqual(self.after["/FILE05"], self.clean["/FILE05"][:1000])
        self.assertEqual([f.op for _, _, f in r.done], ["truncate"])
        self.assertEqual(self.free_blocks(),
                         self.clean_free + 2 * (len(self.clean["/FILE05"]) // SECTOR + 1 - 2))

    def test_unknown_entry_type(self):
        at = self.entry_at(b"FILE03")
        self.disk[at + 0x18] = (self.disk[at + 0x18] & 0xF8) | 6
        r = self.repair(removed=["/FILE03"])
        self.assertEqual([f.op for _, _, f in r.done], ["remove", "free"])

    def test_unknown_type_of_a_folder(self):
        # SUB's entry with a type it can't have, but its label names the root as
        # the parent: it becomes a folder again, and INNER is still there
        at = self.entry_at(b"SUB")
        self.disk[at + 0x18] = (self.disk[at + 0x18] & 0xF8) | 7
        r = self.repair()
        self.assertEqual([f.op for _, _, f in r.done], ["dir"])
        self.assertIn("/SUB/INNER", self.after)

    def test_closed_entry_of_type_0(self):
        at = self.entry_at(b"FILE08")
        self.disk[at + 0x18] &= 0xF8
        self.repair(removed=["/FILE08"])

    def test_folder_reached_twice(self):
        # SHORTCUT made a folder entry leading to SUB: SUB's label names SUB, so
        # SHORTCUT's entry goes
        at = self.entry_at(b"SHORTCUT")
        self.disk[at + 0x18] = (self.disk[at + 0x18] & 0xF8) | cfs_image.FTYPE_DIR
        sub = self.image.address(self.by[b"SUB"].raw[0x14:0x18])
        self.set_pointer(self.by[b"SHORTCUT"].index[0], self.by[b"SHORTCUT"].index[1] + 0x14, sub)
        r = self.repair()
        self.assertEqual([f.op for _, _, f in r.done], ["remove", "free"])
        image = cfs_image.Image(self.path)
        names = [e.name for e in image.root().all_entries()]
        self.assertIn(b"SUB", names)
        self.assertNotIn(b"SHORTCUT", names)

    def test_unclosed_file(self):
        at = self.entry_at(b"FILE06")
        self.disk[at + 0x18] &= 0x7F
        r = self.repair(removed=["/FILE06"])
        self.assertEqual([f.op for _, _, f in r.done], ["remove", "free"])
        self.assertEqual(self.free_blocks(),
                         self.clean_free + 2 * (len(self.clean["/FILE06"]) // SECTOR + 2))

    def test_several_partitions(self):
        # faults in partitions 2 and 3 of a disk with three: each is mended in
        # its own bitmaps, and partition 1 is left as it was
        path = os.path.join(self.tmp, "three.hdd")
        b = CfsBuilder(16384)
        spans = ((b"ONE", 64, 4096), (b"TWO", 4096, 12000), (b"THREE", 12000, 16000))
        for name, start, end in spans:
            root, deleted = b.add_partition(name, start, end)
            b.directory(deleted, b"%DELETED  FILES%", deleted, root, [])
            content = name * 300
            b.directory(root, b" " * 16, root, root,
                        [b.entry(b"F", cfs_image.FTYPE_FILE, b"PRG", len(content),
                                 b.write_file(content))])
        b.save(path)

        def bit(disk, start, n, free):
            g = start + (n - start) // 4096 * 4096
            at = g * SECTOR + ((n - g) >> 3)
            mask = 128 >> ((n - g) & 7)
            disk[at] = disk[at] | mask if free else disk[at] & ~mask & 0xFF

        image = cfs_image.Image(path)
        top = image.root()
        folder = top.child(list(top.entries())[1].index)
        data = folder.open(list(folder.entries())[0].index).where(0)
        disk = bytearray(read(path))
        first = bytes(disk[64 * SECTOR:4096 * SECTOR])
        bit(disk, 4096, data, True)  # partition 2: a sector in use marked free
        bit(disk, 4096, 10000, False)  # partition 2, its second group: lost
        bit(disk, 12000, 15000, False)  # partition 3: lost
        with open(path, "wb") as f:
            f.write(disk)
        kinds = sorted((x.partition, x.kind) for x in cfs_fsck.Fsck(path).run()
                       if x.level != "INFO")
        self.assertEqual(kinds, [(1, "lost"), (1, "marked-free"), (2, "lost")])
        r = cfs_fsck.Repair(path)
        self.assertEqual([str(x) for x in r.run() if x.level != "INFO"], [])
        self.assertEqual(sorted((p, f.op) for _, p, f in r.done),
                         [(1, "free"), (1, "use"), (2, "free")])
        self.assertEqual(read(path)[64 * SECTOR:4096 * SECTOR], first)
        top = cfs_image.Image(path).root()
        for p, (name, _, _) in zip(top.entries(), spans):
            folder = top.child(p.index)
            self.assertEqual(folder.open(list(folder.entries())[0].index).read_all(), name * 300)

    def test_no_boot_sector(self):
        # a disk without a boot sector (as CFSfdisk can make it) is repaired in its
        # own layout: the same as the disk with one, less its first sector
        self.set_free(self.data_of(b"FILE00"), True)
        self.set_free(16000, False)
        whole = os.path.join(self.tmp, "whole.hdd")
        part = os.path.join(self.tmp, "part.hdd")
        with open(whole, "wb") as f:
            f.write(self.disk)
        with open(part, "wb") as f:
            f.write(self.disk[SECTOR:])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cfs_fsck.main(["--repair", "--in-place", whole]), 0)
            self.assertEqual(cfs_fsck.main(["--repair", part]), 0)
        self.assertEqual(read(part), bytes(self.disk[SECTOR:]))  # the file itself: untouched
        copy = cfs_fsck.repaired_name(part)
        self.assertEqual(read(copy), read(whole)[SECTOR:])
        self.assertEqual(cfs_image.Image(copy).skew, 1)
        self.assertEqual(cfs_fsck.Fsck(copy).run(), [])

    def test_saving_into_a_partition_copy(self):
        part = os.path.join(self.tmp, "part.hdd")
        with open(part, "wb") as f:
            f.write(self.disk[SECTOR:])
        image = cfs_image.Image(part)
        w = image.root().create(b"NEW", b"PRG")
        w.write(0, bytes(range(256)) * 9)
        w.close()
        image.close()
        self.assertEqual(files(part)["/NEW"], bytes(range(256)) * 9)
        self.assertEqual(cfs_fsck.Fsck(part).run(), [])
        whole = os.path.join(self.tmp, "whole.hdd")
        with open(whole, "wb") as f:
            f.write(bytes(self.disk[:SECTOR]) + read(part))
        self.assertEqual(cfs_fsck.Fsck(whole).run(), [])
        self.assertEqual(files(whole)["/NEW"], bytes(range(256)) * 9)

    def test_what_is_not_repaired(self):
        at = self.entry_at(b"FILE07")
        self.disk[at + 4] = ord("*")
        with open(self.path, "wb") as f:
            f.write(self.disk)
        before = read(self.path)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cfs_fsck.main(["--repair", self.path]), 1)
        self.assertIn("nothing to repair: the problems above are not repaired", out.getvalue())
        self.assertEqual(read(self.path), before)

    def test_command_line(self):
        self.set_free(self.data_of(b"FILE00"), True)
        with open(self.path, "wb") as f:
            f.write(self.disk)
        before = read(self.path)
        copy = cfs_fsck.repaired_name(self.path)
        self.assertTrue(copy.endswith("games-repaired.hdd"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cfs_fsck.main(["--repair", self.path]), 0)
        self.assertIn("marked 1 sectors used", out.getvalue())
        self.assertIn("0 errors, 0 warnings", out.getvalue())
        self.assertEqual(read(self.path), before)  # the image itself: untouched
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cfs_fsck.main([copy]), 0)
            self.assertEqual(cfs_fsck.main(["--repair", self.path]), 2)  # the copy exists
            nowhere = os.path.join(self.tmp, "no such folder", "x.hdd")
            self.assertEqual(cfs_fsck.main(["--repair", "-o", nowhere, self.path]), 2)
            other = os.path.join(self.tmp, "other.hdd")
            self.assertEqual(cfs_fsck.main(["--repair", "-o", other, self.path]), 0)
            self.assertEqual(read(other), read(copy))
            self.assertEqual(cfs_fsck.main(["--repair", "--in-place", self.path]), 0)
        self.assertEqual(read(self.path), read(copy))


def noise(n, seed):
    """n bytes, different in every sector (quick to make)."""
    return b"".join(hashlib.sha256(b"%d.%d" % (seed, i)).digest()
                    for i in range((n + 31) // 32))[:n]


def crowded_image(path):
    """Two folders and their files in the first three of five groups, the free
    space after them, as a disk filled from the start leaves it: a save into
    any folder reads two full bitmap sectors first. SUB2/BIG has holes."""
    total = 64 + 5 * 4096 + 1
    b = CfsBuilder(total)
    root, deleted = b.add_partition(b"GAMES", 64, total - 1)
    sub1, sub2 = b.take(), b.take()
    one = []
    for i in range(15):  # with the label, one folder sector
        data = noise(300 * 1024 - i * 999, i)
        one.append(b.entry(b"GAME%02d" % i, cfs_image.FTYPE_FILE, b"PRG", len(data),
                           b.write_file(data)))
    big = noise(16 * CHUNK * SECTOR + 77, 100)
    two = [b.entry(b"BIG", cfs_image.FTYPE_FILE, b"BIN", len(big),
                   b.write_file(big, holes=range(5, 8)))]
    for i in range(3):
        data = noise(5000 + i, 200 + i)
        two.append(b.entry(b"SMALL%d" % i, cfs_image.FTYPE_FILE, b"SEQ", len(data),
                           b.write_file(data), hidden=i == 1))
    b.directory(sub1, b"SUB1", sub1, root, one)
    b.directory(sub2, b"SUB2", sub2, root, two)
    b.directory(deleted, b"%DELETED  FILES%", deleted, root, [], made_by_format="deleted")
    b.directory(root, b"GAMES DISK", root, root, [
        b.entry(b"%DELETED  FILES%", cfs_image.FTYPE_DIR, b"DIR", pointer=deleted,
                hidden=True, locked=True),
        b.entry(b"SUB1", cfs_image.FTYPE_DIR, b"DIR", pointer=sub1),
        b.entry(b"SUB2", cfs_image.FTYPE_DIR, b"DIR", pointer=sub2)], made_by_format="root")
    b.save(path)


class Optimize(unittest.TestCase):
    """cfs_fsck.py --optimize: the last sectors of every group are freed by moving
    whole files lower down; nothing but bitmaps, tree slots and the moved data
    changes, every file reads as before, and a save searches no full group."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cfs-opt-")
        self.path = os.path.join(self.tmp, "games.hdd")
        crowded_image(self.path)

    def tearDown(self):
        remove_tree(self.tmp)

    def check(self):
        f = cfs_fsck.Fsck(self.path)
        findings = f.run()
        self.assertEqual([str(x) for x in findings if x.level != "INFO"], [])
        return f.partitions[0]

    def test_saves_search_no_full_group(self):
        before_p = self.check()
        self.assertEqual({c for c, _ in cfs_fsck.search_lengths(before_p)}, {2})
        before = read(self.path)
        contents = files(self.path)
        self.assertEqual(len(contents), 19)
        o = cfs_fsck.Optimizer(self.path)
        (r,) = o.run()
        self.assertEqual(r["spread"], 512)
        self.assertTrue(r["files"])
        self.assertEqual((r["pieces"], r["left"]), (0, 0))
        self.assertEqual(r["sectors"], sum(len(old) for _, _, old, _ in o.moved))
        p = self.check()
        self.assertEqual({c for c, _ in cfs_fsck.search_lengths(p)}, {0})
        self.assertEqual(files(self.path), contents)
        self.assertEqual((p.files, p.data, p.free_bits),
                         (before_p.files, before_p.data, before_p.free_bits))
        # the last 512 data sectors of every group hold no file data now
        g = cfs_fsck.GROUP
        for _, _, _, new in o.moved:
            self.assertTrue(all((n - 64) % g < g - 512 for n in new))
            self.assertEqual(new, list(range(new[0], new[0] + len(new))))  # in one piece
        # what changed: bitmaps, the moved files' tree nodes, and the sectors moved to
        after = read(self.path)
        disk = cfs_fsck.Disk(self.path)
        allowed = {64 + k * g for k in range(5)}
        for _, path, old, new in o.moved:
            image = cfs_image.Image(self.path)
            allowed |= {node for node, _ in cfs_fsck.tree_slots(disk, self.root_of(image, path))
                        .values()}
            allowed |= set(new)
            for o_, n in zip(old, new):  # copied as stored
                self.assertEqual(after[n * SECTOR:(n + 1) * SECTOR],
                                 before[o_ * SECTOR:(o_ + 1) * SECTOR])
        disk.close()
        changed = {n for n in range(len(before) // SECTOR)
                   if before[n * SECTOR:(n + 1) * SECTOR] != after[n * SECTOR:(n + 1) * SECTOR]}
        self.assertTrue(changed <= allowed, sorted(changed - allowed)[:10])
        # done once is done: a second run moves nothing
        (r,) = cfs_fsck.Optimizer(self.path).run()
        self.assertEqual(r["files"], 0)
        self.assertEqual(read(self.path), after)

    @staticmethod
    def root_of(image, path):
        folder = image.root()
        names = path.strip("/").split("/")
        for name in names[:-1]:
            folder = folder.child(next(e.index for e in folder.all_entries()
                                       if e.name == name.encode("latin-1")))
        e = next(e for e in folder.all_entries() if e.name == names[-1].encode("latin-1"))
        return image.address(e.raw[0x14:0x18])

    def test_a_disk_with_problems_is_left_alone(self):
        disk = bytearray(read(self.path))
        disk[64 * SECTOR + 300] = 0xFF  # sectors in use marked free
        with open(self.path, "wb") as f:
            f.write(disk)
        with self.assertRaises(cfs_fsck.NotClean):
            cfs_fsck.Optimizer(self.path).run()
        self.assertEqual(read(self.path), bytes(disk))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cfs_fsck.main(["--optimize", self.path]), 1)
        self.assertIn("repair it first", out.getvalue())
        self.assertFalse(os.path.exists(cfs_fsck.repaired_name(self.path, "optimized")))

    def test_write_protected_partition(self):
        disk = bytearray(read(self.path))
        for table in (1, len(disk) // SECTOR - 1):
            disk[table * SECTOR + 0x10] &= ~0x10 & 0xFF
        with open(self.path, "wb") as f:
            f.write(disk)
        (r,) = cfs_fsck.Optimizer(self.path).run()
        self.assertEqual(r["skipped"], "write protected")
        self.assertEqual(read(self.path), bytes(disk))

    def test_command_line(self):
        before = read(self.path)
        copy = cfs_fsck.repaired_name(self.path, "optimized")
        self.assertTrue(copy.endswith("games-optimized.hdd"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cfs_fsck.main(["--optimize", self.path]), 0)
        text = out.getvalue()
        self.assertIn("the last 512 data sectors of each group kept free: moved", text)
        self.assertIn("before, half of the folders 2 or fewer, the most 2; now, half of the "
                      "folders 0 or fewer, the most 0", text)
        self.assertEqual(read(self.path), before)  # the image itself: untouched
        self.assertEqual(files(copy), files(self.path))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cfs_fsck.main(["--optimize", self.path]), 2)  # the copy exists
            self.assertEqual(cfs_fsck.main(["--optimize", "--in-place", copy]), 0)
        self.assertIn("nothing to move", out.getvalue())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cfs_fsck.main(["--optimize", "--repair", copy])


class Writer(unittest.TestCase):
    """Writing into a CFS image: every change leaves a disk cfs_fsck.py finds clean,
    and a fresh reader sees what was written."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cfs-write-")
        self.path = os.path.join(self.tmp, "games.hdd")
        self.contents, self.free = demo_image(self.path)
        self.image = cfs_image.Image(self.path)
        self.root = self.image.root()

    def tearDown(self):
        self.image.close()
        remove_tree(self.tmp)

    def problems(self):
        return ["%s %s" % (x.level, x.message) for x in cfs_fsck.Fsck(self.path).run()
                if x.level != "INFO"]

    def fresh(self):
        """A new reader of the image file, and its root folder."""
        image = cfs_image.Image(self.path)
        return image, image.root()

    def by_name(self, folder, name, ftype=None):
        for e in folder.all_entries():
            if e.name == name and (ftype is None or e.type_name == ftype):
                return e
        return None

    def save(self, folder, name, data, ftype=b"PRG", pieces=(1000,)):
        f = folder.create(name, ftype)
        pos, i = 0, 0
        while pos < len(data):
            n = pieces[i % len(pieces)]
            f.write(pos, data[pos:pos + n])
            pos += n
            i += 1
        f.close()

    def read_back(self, name, folder_name=None):
        _, root = self.fresh()
        folder = root
        if folder_name:
            folder = root.child(self.by_name(root, folder_name, b"DIR").index)
        e = self.by_name(folder, name)
        return folder.open(e.index).read_all(), e

    def test_save_and_read_back(self):
        data = pattern(150000, 7)  # three chunks: the root node and two children
        self.save(self.root, b"NEW", data, pieces=(1000, 254, 4096, 1))
        got, e = self.read_back(b"NEW")
        self.assertEqual(got, data)
        self.assertTrue(e.closed)
        self.assertEqual(e.type_name, b"PRG")
        self.assertAlmostEqual(e.mtime, time.time(), delta=5)
        self.assertEqual(self.problems(), [])
        sectors = 3 + (150000 + 511) // 512  # three tree nodes
        self.assertEqual(self.fresh()[1].blocks_free(), self.free - 2 * sectors)
        self.assertEqual(self.root.blocks_free(), self.free - 2 * sectors)

    def test_placement(self):
        # as IDEDOS: the tree node near the folder, in group positions 2-127,
        # the data from position 128 on, in one piece
        path = os.path.join(self.tmp, "empty.hdd")
        b = CfsBuilder(40000)
        root, deleted = b.add_partition(b"EMPTY", 64, 39999)
        b.directory(deleted, b"%DELETED  FILES%", deleted, root, [], made_by_format="deleted")
        b.directory(root, b"EMPTY", root, root,
                    [b.entry(b"%DELETED  FILES%", cfs_image.FTYPE_DIR, b"DIR", pointer=deleted,
                             hidden=True, locked=True)], made_by_format="root")
        b.save(path)
        self.path = path
        image = cfs_image.Image(path)
        self.save(image.root(), b"NEW", pattern(5000, 1))
        image.close()
        image, root = self.fresh()
        e = self.by_name(root, b"NEW")
        f = root.open(e.index)
        start = image.partitions[0].start
        self.assertTrue(2 <= (f.root - start) % 4096 < 128)
        data = [f.where(i) for i in range(10)]
        self.assertTrue(all((n - start) % 4096 >= 128 for n in data))
        self.assertEqual(data, list(range(data[0], data[0] + 10)))

    def test_overwrite_and_truncate(self):
        e = self.by_name(self.root, b"FILE05")
        f = self.root.open_write(e.index, truncate=True)
        f.write(0, b"short")
        f.close()
        self.assertEqual(self.read_back(b"FILE05")[0], b"short")
        self.assertEqual(self.problems(), [])
        data = pattern(300000, 3)  # five chunks
        self.save(self.root, b"LONG", data)
        e = self.by_name(self.root, b"LONG")
        for size in (200000, 65537, 65536, 1000, 0):
            f = self.root.open_write(e.index, truncate=False)
            f.truncate(size)
            f.close()
            self.assertEqual(self.read_back(b"LONG")[0], data[:size])
            self.assertEqual(self.problems(), [])
        f = self.root.open_write(e.index, truncate=False)
        f.truncate(70000)  # longer: zeros, in a hole
        f.close()
        self.assertEqual(self.read_back(b"LONG")[0], bytes(70000))
        self.assertEqual(self.problems(), [])
        # FILE05 went from 10 data sectors to 1; LONG keeps its tree root
        self.assertEqual(self.fresh()[1].blocks_free(), self.free + 2 * 9 - 2)

    def test_write_in_the_middle(self):
        data = bytearray(pattern(3000, 4))
        self.save(self.root, b"MID", bytes(data))
        e = self.by_name(self.root, b"MID")
        f = self.root.open_write(e.index, truncate=False)
        f.write(1000, b"x" * 700)
        f.close()
        data[1000:1700] = b"x" * 700
        self.assertEqual(self.read_back(b"MID")[0], bytes(data))

    def test_scratch_frees_everything(self):
        self.save(self.root, b"GONE", pattern(70000, 5))
        e = self.by_name(self.root, b"GONE")
        self.root.delete(e.index)
        self.assertIsNone(self.by_name(self.fresh()[1], b"GONE"))
        self.assertEqual(self.fresh()[1].blocks_free(), self.free)
        self.assertEqual(self.problems(), [])
        e = self.by_name(self.root, b"FILE00")
        self.root.delete(e.index)
        self.assertEqual(self.problems(), [])

    def test_scratch_takes_an_empty_sector_out_of_the_folder(self):
        root_sectors = len(list(self.root._sectors()))
        for i in range(40):  # past the root's free entries: the folder grows
            self.save(self.root, b"T%02d" % i, b"x")
        grown = len(list(self.root._sectors()))
        self.assertGreater(grown, root_sectors)
        self.assertEqual(self.problems(), [])
        for i in range(40):
            self.root.delete(self.by_name(self.root, b"T%02d" % i).index)
        self.assertEqual(len(list(self.root._sectors())), root_sectors)
        self.assertEqual(self.fresh()[1].blocks_free(), self.free)
        self.assertEqual(self.problems(), [])

    def test_folders(self):
        sub = self.root.mkdir(b"NEWDIR")
        self.save(sub, b"IN", b"inside")
        self.assertEqual(self.read_back(b"IN", b"NEWDIR")[0], b"inside")
        self.assertEqual(self.problems(), [])
        e = self.by_name(self.root, b"NEWDIR")
        with self.assertRaises(OSError) as cm:
            self.root.rmdir(e.index)
        self.assertEqual(cm.exception.errno, errno.ENOTEMPTY)
        sub.delete(self.by_name(sub, b"IN").index)
        self.root.rmdir(e.index)
        self.assertIsNone(self.by_name(self.fresh()[1], b"NEWDIR"))
        self.assertEqual(self.fresh()[1].blocks_free(), self.free)
        self.assertEqual(self.problems(), [])
        image, root = self.fresh()
        label = image.sector(sub.first)
        self.assertEqual(label[:16], b"NEWDIR          ")
        self.assertEqual(label[0x18], 0x7B)

    def test_names(self):
        for name, ftype in ((b"A*B", b"PRG"), (b"", b"PRG"), (b"X" * 17, b"PRG"),
                            (b"OK", b"DIR"), (b"OK", b"REL"), (b"OK", b"X"), (b"OK", b"A B")):
            with self.assertRaises(OSError) as cm:
                self.root.create(name, ftype)
            self.assertEqual(cm.exception.errno, errno.EINVAL, (name, ftype))
        with self.assertRaises(OSError) as cm:
            self.root.create(b"FILE01", b"PRG")
        self.assertEqual(cm.exception.errno, errno.EEXIST)
        self.root.create(b"FILE01", b"S").close()  # unique per name and type
        self.assertEqual(self.by_name(self.fresh()[1], b"FILE01", b"SEQ").size, 0)
        self.assertEqual(self.problems(), [])

    def test_rename(self):
        root = self.root
        e = self.by_name(root, b"FILE00")
        root.rename(e.index, root, b"RENAMED", b"SEQ")
        image, fresh = self.fresh()
        self.assertIsNone(self.by_name(fresh, b"FILE00"))
        moved = self.by_name(fresh, b"RENAMED", b"SEQ")
        self.assertEqual(moved.size, e.size)
        self.assertEqual(fresh.open(moved.index).read_all(), self.contents[b"FILE00"])
        image.close()
        for name, ftype, err in ((b"FILE01", None, errno.EEXIST),
                                 (b"X", b"A", errno.EINVAL), (b"X", b"DEL", errno.EINVAL)):
            with self.assertRaises(OSError) as cm:
                root.rename(self.by_name(root, b"FILE02").index, root, name, ftype)
            self.assertEqual(cm.exception.errno, err)
        with self.assertRaises(OSError) as cm:  # a folder keeps its type
            root.rename(self.by_name(root, b"SUB").index, root, b"SUB", b"PRG")
        self.assertEqual(cm.exception.errno, errno.EINVAL)
        # the same name with another type is another file
        root.rename(self.by_name(root, b"FILE02").index, root, b"FILE01", b"USR")
        self.assertEqual(self.problems(), [])

    def test_move(self):
        root = self.root
        a = root.mkdir(b"A")
        b = root.mkdir(b"B")
        root.rename(self.by_name(root, b"FILE03").index, a, b"FILE03")
        root.rename(self.by_name(root, b"B").index, a, b"B2")  # a folder into A
        b2 = a.child(self.by_name(a, b"B2").index)
        with self.assertRaises(OSError) as cm:  # A into its own child
            root.rename(self.by_name(root, b"A").index, b2, b"A")
        self.assertEqual(cm.exception.errno, errno.ELOOP)
        image, fresh = self.fresh()
        self.assertIsNone(self.by_name(fresh, b"FILE03"))
        self.assertIsNone(self.by_name(fresh, b"B"))
        fa = fresh.child(self.by_name(fresh, b"A").index)
        self.assertEqual(fa.open(self.by_name(fa, b"FILE03").index).read_all(),
                         self.contents[b"FILE03"])
        self.assertIsNotNone(self.by_name(fa, b"B2"))
        image.close()
        del b
        self.assertEqual(self.problems(), [])  # the label's parent moved along

    def test_lock_hide_header(self):
        root = self.root
        index = self.by_name(root, b"FILE04").index
        root.toggle_lock(index)
        self.assertFalse(self.by_name(root, b"FILE04").writeable)
        self.assertFalse(self.by_name(root, b"FILE04").deleteable)
        with self.assertRaises(OSError) as cm:
            root.open_write(index, True)
        self.assertEqual(cm.exception.errno, errno.EROFS)
        root.toggle_lock(index)
        self.assertTrue(self.by_name(root, b"FILE04").writeable)
        root.toggle_hidden(index)
        self.assertTrue(self.by_name(root, b"FILE04").hidden)
        sub = root.child(self.by_name(root, b"SUB").index)
        sub.set_header(b"A HEADER LONGER THAN 16")
        image, fresh = self.fresh()
        fsub = fresh.child(self.by_name(fresh, b"SUB").index)
        self.assertEqual(fsub.disk_name(), b"A HEADER LONGER ")
        image.close()
        # a locked folder takes nothing new
        root.toggle_lock(self.by_name(root, b"SUB").index)
        sub = root.child(self.by_name(root, b"SUB").index)
        with self.assertRaises(OSError) as cm:
            sub.create(b"NEW", b"PRG")
        self.assertEqual(cm.exception.errno, errno.EROFS)
        self.assertEqual(self.problems(), [])

    def test_links(self):
        root = self.root
        self.assertEqual(root.read_link(self.by_name(root, b"SHORTCUT").index), b"SUB/INNER")
        root.write_link(b"TOFILE", b"FILE08")
        e = self.by_name(root, b"TOFILE", b"LNK")
        self.assertEqual((e.ftype, e.size), (cfs_image.FTYPE_LNK, 6))
        with self.assertRaises(OSError) as cm:
            root.write_link(b"TOFILE", b"FILE09")
        self.assertEqual(cm.exception.errno, errno.EEXIST)
        root.write_link(b"TOFILE", b"1//SUB/:INNER,PRG", replace=True)
        image, fresh = self.fresh()
        self.assertEqual(fresh.read_link(self.by_name(fresh, b"TOFILE").index),
                         b"1//SUB/:INNER,PRG")
        image.close()
        self.assertEqual(self.problems(), [])

    def test_refused(self):
        with self.assertRaises(OSError) as cm:
            self.root.open_write(self.by_name(self.root, b"LOCKED").index, True)
        self.assertEqual(cm.exception.errno, errno.EROFS)
        deleted = self.root.child(self.by_name(self.root, b"%DELETED  FILES%").index)
        with self.assertRaises(OSError) as cm:
            deleted.create(b"NO", b"PRG")
        self.assertEqual(cm.exception.errno, errno.EACCES)
        with self.assertRaises(OSError) as cm:
            self.root.rmdir(self.by_name(self.root, b"%DELETED  FILES%").index)
        self.assertEqual(cm.exception.errno, errno.EACCES)

    def test_folder_full(self):
        made = 0
        with self.assertRaises(OSError) as cm:
            while made < 2000:
                self.root.create(b"F%04d" % made, b"PRG").close()
                made += 1
        self.assertEqual(cm.exception.errno, errno.ENOSPC)
        self.assertEqual(len(list(self.root._sectors())), 64)
        self.assertEqual(len(list(self.root.all_entries())), 64 * 16 - 1)
        self.assertEqual(self.problems(), [])

    def test_partition_full(self):
        f = self.root.create(b"HUGE", b"PRG")
        with self.assertRaises(OSError) as cm:
            f.write(0, bytes(range(256)) * 2 * 20000)
        self.assertEqual(cm.exception.errno, errno.ENOSPC)
        f.close()
        self.assertEqual(self.fresh()[1].blocks_free(), 0)
        self.assertEqual(self.problems(), [])

    def test_a_save_cut_short_is_an_unclosed_file(self):
        f = self.root.create(b"CUT", b"PRG")
        f.write(0, pattern(3000, 2))
        f.image.close()  # no close(): as if the machine stopped
        found = cfs_fsck.Fsck(self.path).run()
        self.assertEqual(sorted({x.kind for x in found if x.level != "INFO"}), ["unclosed"])

    def test_chs_disk(self):
        path = os.path.join(self.tmp, "chs.hdd")
        free = demo_image(path, chs=(16, 63))[1]
        image = cfs_image.Image(path)
        root = image.root()
        data = pattern(70000, 9)
        self.save(root, b"CHS", data)
        root.mkdir(b"D")
        image.close()
        image = cfs_image.Image(path)
        e = self.by_name(image.root(), b"CHS")
        self.assertEqual(image.root().open(e.index).read_all(), data)
        self.assertEqual([x.message for x in cfs_fsck.Fsck(path).run() if x.level != "INFO"], [])
        self.assertEqual(image.root().blocks_free(), free - 2 * (2 + 137 + 1))

    def test_time_round_trip(self):
        when = time.mktime((2026, 12, 21, 14, 5, 9, 0, 0, -1))
        self.assertEqual(cfs_image.decode_time(cfs_image.encode_time(when)), when)


if __name__ == "__main__":
    unittest.main()
