#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for cbm_image.py.

With VICE's c1541 on the PATH (or in C1541): D64, D71 and D81 images are made
with known files and read back, the listing compared with c1541's own. Without
it, a D64 built here by hand is read.

    python test_cbm_image.py
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import cbm_image  # noqa: E402
from cbm_image import Image  # noqa: E402


def find_c1541():
    exe = os.environ.get("C1541") or shutil.which("c1541")
    if not exe and os.path.exists("C:/app/gtkvice/bin/c1541.exe"):
        exe = "C:/app/gtkvice/bin/c1541.exe"
    return exe


C1541 = find_c1541()


def data(n, seed):
    return bytes((i * seed + n) & 0xff for i in range(n))


def blank_d64(name=b"HAND MADE", disk_id=b"HM"):
    """A formatted 35-track D64 with one 3-block PRG, written here by hand."""
    img = bytearray(174848)

    def offset(t, s):
        pos = 0
        for tt in range(1, t):
            pos += cbm_image._zone_sectors(tt) * 256
        return pos + s * 256

    bam = bytearray(256)
    bam[0:4] = b"\x12\x01\x41\x00"
    for t in range(1, 36):
        n = cbm_image._zone_sectors(t)
        bam[4 * t:4 * t + 4] = bytes((n,)) + ((1 << n) - 1).to_bytes(3, "little")
    bam[0x90:0xa0] = name.ljust(16, b"\xa0")
    bam[0xa0:0xa2] = b"\xa0\xa0"
    bam[0xa2:0xa4] = disk_id
    bam[0xa4:0xa7] = b"\xa02A"
    bam[0xa7:0xab] = b"\xa0" * 4
    # the file: 17/0 -> 17/10 -> 17/20, 600 bytes; the directory block 18/1
    content = data(600, 7)
    chain = [(17, 0), (17, 10), (17, 20)]
    for i, (t, s) in enumerate(chain):
        part = content[i * 254:(i + 1) * 254]
        blk = bytearray(256)
        if i + 1 < len(chain):
            blk[0:2] = bytes(chain[i + 1])
        else:
            blk[0:2] = bytes((0, len(part) + 1))
        blk[2:2 + len(part)] = part
        img[offset(t, s):offset(t, s) + 256] = blk
    bam[4 * 17] -= 3
    bam[4 * 18] -= 2
    img[offset(18, 0):offset(18, 0) + 256] = bam
    d = bytearray(256)
    d[0:2] = b"\x00\xff"
    d[2] = 0x82 | 0x40  # PRG, locked
    d[3:5] = b"\x11\x00"
    d[5:21] = b"HELLO".ljust(16, b"\xa0")
    d[30:32] = (3).to_bytes(2, "little")
    d[32 + 2] = 0x01  # SEQ, not closed (splat), empty chain
    d[32 + 5:32 + 21] = b"SPLAT".ljust(16, b"\xa0")
    img[offset(18, 1):offset(18, 1) + 256] = d
    return bytes(img), content


class HandMade(unittest.TestCase):
    def test_hand_made_d64(self):
        raw, content = blank_d64()
        img = Image(raw, "d64")
        self.assertEqual(img.disk_name(), b"HAND MADE")
        self.assertEqual(img.disk_id(), b"HM\xa02A")
        entries = img.entries()
        self.assertEqual([e.name for e in entries], [b"HELLO", b"SPLAT"])
        hello, splat = entries
        self.assertEqual((hello.type_name, hello.closed, hello.locked, hello.blocks), (b"PRG", True, True, 3))
        self.assertEqual((splat.type_name, splat.closed), (b"SEQ", False))
        self.assertEqual(img.read_file(hello), content)
        self.assertEqual(img.blocks_free(), 664 - 3)

    def test_40_track_d64(self):
        """Tracks 36-40 of a D64 have 17 sectors (only a D71 repeats the zones there)."""
        img = Image(bytes(196608), "d64")
        self.assertEqual(sum(img.sectors_on(t) for t in range(1, 41)), 768)
        self.assertFalse(img.valid(36, 17))
        raw = bytearray(blank_d64()[0] + bytes(196608 - 174848))
        # a file in 36/0 -> 40/16, read through the right offsets
        a = sum(cbm_image._zone_sectors(t) * 256 for t in range(1, 36))
        b = a + 4 * 17 * 256 + 16 * 256
        raw[a:a + 256] = bytes((40, 16)) + bytes(range(254))
        raw[b:b + 256] = bytes((0, 11)) + b"0123456789" + bytes(244)
        d = bytearray(blank_d64()[0][sum(cbm_image._zone_sectors(t) * 256 for t in range(1, 18)) + 256:][:256])
        pos = sum(cbm_image._zone_sectors(t) * 256 for t in range(1, 18)) + 256
        raw[pos + 64 + 2:pos + 64 + 5] = bytes((0x82, 36, 0))
        raw[pos + 64 + 5:pos + 64 + 21] = b"FAR".ljust(16, b"\xa0")
        raw[pos + 64 + 30] = 2
        img = Image(bytes(raw), "d64")
        far = [e for e in img.entries() if e.name == b"FAR"][0]
        self.assertEqual(img.read_file(far), bytes(range(254)) + b"0123456789")

    def test_last_index_below_2_reads_the_whole_sector(self):
        raw = bytearray(blank_d64()[0])
        pos = sum(cbm_image._zone_sectors(t) * 256 for t in range(1, 17)) + 20 * 256
        raw[pos + 1] = 0
        img = Image(bytes(raw), "d64")
        self.assertEqual(len(img.read_file(img.entries()[0])), 3 * 254)

    def test_every_size_fits_its_layout(self):
        for kind, sizes in (("d64", cbm_image.D64_SIZES), ("d71", cbm_image.D71_SIZES),
                            ("d81", cbm_image.D81_SIZES)):
            for size in sizes:
                Image(bytes(size), kind)  # raises when the layout doesn't fit

    def test_wrong_size_and_kind(self):
        with self.assertRaises(cbm_image.ImageError):
            Image(bytes(1000), "d64")
        self.assertEqual(cbm_image.kind_of("A.D64"), "d64")
        self.assertEqual(cbm_image.kind_of("b.d81"), "d81")
        self.assertIsNone(cbm_image.kind_of("c.prg"))

    def test_loops_and_bad_links_end(self):
        raw, _ = blank_d64()
        raw = bytearray(raw)
        # make the file's last block point back at its first: reading must stop
        pos = sum(cbm_image._zone_sectors(t) * 256 for t in range(1, 17)) + 20 * 256
        raw[pos:pos + 2] = b"\x11\x00"
        img = Image(bytes(raw), "d64")
        self.assertEqual(len(img.read_file(img.entries()[0])), 3 * 254)


@unittest.skipUnless(C1541, "VICE's c1541 is not installed")
class AgainstC1541(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cbmimg-")
        self.files = {
            "one": data(100, 3),            # one block
            "exact": data(254 * 2, 5),      # ends on a block boundary
            "big": data(254 * 40 + 17, 11),
        }
        for name, content in self.files.items():
            with open(os.path.join(self.tmp, name), "wb") as f:
                f.write(content)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, kind):
        path = os.path.join(self.tmp, "test." + kind)
        args = [C1541, "-format", "test disk,ab", kind, path]
        args += ["-write", os.path.join(self.tmp, "one"), "one"]
        args += ["-write", os.path.join(self.tmp, "exact"), "exact,s"]
        args += ["-write", os.path.join(self.tmp, "big"), "big"]
        subprocess.run(args, check=True, capture_output=True)
        listing = subprocess.run([C1541, "-attach", path, "-list"], check=True,
                                 capture_output=True, text=True).stdout
        return path, listing

    def check(self, kind):
        path, listing = self.make(kind)
        img = Image.open(path)
        self.assertEqual(img.disk_name().decode("latin-1").lower(), "test disk")
        self.assertEqual(img.disk_id()[:2], b"AB")
        lines = [ln for ln in listing.splitlines() if re.match(r'^\d+\s+"', ln)][1:]  # not the header
        theirs = [(int(ln.split()[0]), re.search(r'"(.*)"', ln).group(1), ln.split()[-1])
                  for ln in lines]
        mine = [(e.blocks, e.name.decode("latin-1").lower(), e.type_name.decode().lower())
                for e in img.entries()]
        self.assertEqual(mine, theirs)
        free = int(re.search(r"(\d+) blocks free", listing).group(1))
        self.assertEqual(img.blocks_free(), free)
        by_name = {e.name.decode("latin-1").lower(): e for e in img.entries()}
        for name, content in self.files.items():
            self.assertEqual(img.read_file(by_name[name]), content, name)

    def test_d64(self):
        self.check("d64")

    def test_d71(self):
        self.check("d71")

    def test_d81(self):
        self.check("d81")


if __name__ == "__main__":
    unittest.main()
