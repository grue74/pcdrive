#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Disk images as folders on the PCLink side (PCLinkServer(images=True)).

A scripted C64 (pclink_c64.py) talks the real protocol to the server over
TCP, like the Ultimate's PCLink port: it lists a share holding .d64 and .d81
files, CDs into them, lists and LOADs, and checks that nothing can be
written inside. With VICE's c1541 the images are made with it; without it,
a D64 built by hand is used and the D81 tests are skipped.

    python test_pclink_images.py
"""

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pclink  # noqa: E402
from pclink_c64 import C64Link  # noqa: E402,F401
from test_cbm_image import C1541, blank_d64, data  # noqa: E402
from test_pclink import Listener, remove_tree, single_partitions  # noqa: E402

SECTOR = 512


class Server:
    def __init__(self, partitions, port, images, image_writes=False):
        self.stop_event = threading.Event()
        self.lines = []
        self.server = pclink.PCLinkServer(partitions, log=lambda level, text: self.lines.append(text),
                                          images=images, image_writes=image_writes)
        self.driver = pclink.ViceDriver("127.0.0.1", port, log=lambda *a: None, stop=self.stop_event)
        self.thread = threading.Thread(target=pclink.run_link,
                                       args=(self.server, self.driver, self.stop_event), daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(5)


def loaded(reply):
    """The file bytes of a load() reply (one read call: files up to 64 KB)."""
    assert reply[0] == 0x80, reply[:8]
    length = int.from_bytes(reply[2:6], "little")
    pos = 9  # open reply, its trailer, the read status and its trailer
    out = bytearray()
    while len(out) < length:
        out += reply[pos:pos + SECTOR]
        pos += SECTOR + 2
    return bytes(out[:length])


def listing(reply):
    """The BASIC lines of a cooked $ listing: (number, text) pairs."""
    body = loaded(reply)[2:]
    lines = []
    while len(body) >= 4 and body[0:2] != b"\0\0":
        n = body[2] | body[3] << 8
        end = body.index(b"\0", 4)
        lines.append((n, body[4:end]))
        body = body[end + 1:]
    return lines


class Images(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pclink-img-")
        self.root = os.path.join(self.tmp, "share")
        os.makedirs(os.path.join(self.root, "sub"))
        with open(os.path.join(self.root, "hello.prg"), "wb") as f:
            f.write(b"\x01\x08hello")
        with open(os.path.join(self.root, "broken.d64"), "wb") as f:
            f.write(bytes(1000))  # not an image size: stays a plain file
        raw, self.hand_content = blank_d64(b"HAND MADE", b"HM")
        with open(os.path.join(self.root, "hand.d64"), "wb") as f:
            f.write(raw)
        self.files = {"ONE": data(100, 3), "BIG": data(254 * 40 + 17, 11), "TEXT": b"line\r" * 300}
        if C1541:
            src = os.path.join(self.tmp, "src")
            os.mkdir(src)
            for kind in ("d64", "d81"):
                args = [C1541, "-format", "pc disk,pd", kind, os.path.join(self.root, "games." + kind)]
                for name, content in self.files.items():
                    path = os.path.join(src, name)
                    with open(path, "wb") as f:
                        f.write(content)
                    args += ["-write", path, name.lower() + (",s" if name == "TEXT" else "")]
                subprocess.run(args, check=True, capture_output=True)
        self.before = self.snapshot()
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

    def snapshot(self):
        out = {}
        for d, _, fs in os.walk(self.root):
            for f in fs:
                p = os.path.join(d, f)
                st = os.stat(p)
                out[os.path.relpath(p, self.root)] = (st.st_size, st.st_mtime_ns)
        return out

    def connect(self, images=True, writable=True):
        s = Server(single_partitions(self.root, writable), self.listener.port, images)
        self.servers.append(s)
        link = self.listener.accept()
        self.links.append(link)
        return link

    @staticmethod
    def text(reply):
        return reply[1:1 + reply[0]]

    # --- the share's own listing --------------------------------------------------

    def test_images_list_as_folders(self):
        c = self.connect()
        lines = listing(c.load(0, b"$"))
        names = {t.split(b'"')[1]: t.split(b'"')[2].strip() for _, t in lines[1:-1]}
        self.assertEqual(names[b"HAND.D64"], b"DIR")
        self.assertEqual(names[b"SUB"], b"DIR")
        self.assertEqual(names[b"BROKEN"], b"D64")  # wrong size: a plain file
        self.assertEqual(names[b"HELLO"], b"PRG")

    def test_off_by_default_nothing_changes(self):
        c = self.connect(images=False)
        lines = listing(c.load(0, b"$"))
        names = {t.split(b'"')[1]: t.split(b'"')[2].strip() for _, t in lines[1:-1]}
        self.assertEqual(names[b"HAND"], b"D64")
        self.assertEqual(self.text(c.status(b"CD:HAND.D64"))[:2], b"39")

    # --- inside an image --------------------------------------------------------------

    def test_cd_list_load_hand_made(self):
        c = self.connect()
        self.assertEqual(self.text(c.status(b"CD:HAND.D64"))[:2], b"00")
        lines = listing(c.load(0, b"$"))
        self.assertEqual(lines[0][1], b'\x12"HAND MADE       " HM 2A')
        self.assertEqual(lines[1][0], 3)
        self.assertIn(b'"HELLO"', lines[1][1])
        self.assertTrue(lines[1][1].rstrip().endswith(b"PRG<"), lines[1][1])  # locked
        self.assertIn(b"*SEQ", lines[2][1])  # not closed
        self.assertEqual(lines[-1], (661, b"BLOCKS FREE.             "))
        r = c.load(0, b"HELLO")
        self.assertEqual(loaded(r), self.hand_content)
        self.assertEqual(int.from_bytes(r[2:6], "little"), len(self.hand_content))
        self.assertEqual(loaded(c.load(0, b"HE*")), self.hand_content)
        # the splat file can't be opened, as on a drive
        self.assertEqual(c.load(0, b"SPLAT")[0], 0x80 | pclink.ER_FILE_NOT_FOUND)
        # and back out
        self.assertEqual(self.text(c.status(b"CD:_"))[:2], b"00")
        self.assertIn(b'"HAND.D64"', b"".join(t for _, t in listing(c.load(0, b"$"))))

    def test_names_inside_an_image_stay_exact(self):
        c = self.connect()
        self.assertEqual(self.text(c.status(b"CD:HAND.D64"))[:2], b"00")
        self.assertEqual(c.load(0, b"\xc8ELLO")[0], 0x80 | pclink.ER_FILE_NOT_FOUND)
        self.assertEqual(loaded(c.load(0, b"HELLO")), self.hand_content)

    def test_raw_listing_inside(self):
        """The file manager's listing ($ on channels 2-14): 32-byte entries."""
        c = self.connect()
        c.status(b"CD:HAND.D64")
        body = loaded(c.load(2, b"$"))
        entries = [body[i:i + 32] for i in range(33, len(body), 32)]  # after a 33-byte header
        entries = [e for e in entries if e[0]]
        self.assertEqual([e[0:16].rstrip(b"\0") for e in entries], [b"HELLO", b"SPLAT"])
        hello, splat = entries
        self.assertEqual(int.from_bytes(hello[16:20], "little"), 3 * 256)
        self.assertEqual(hello[25:28], b"PRG")
        self.assertEqual(hello[24] & (pclink.A_ANY | pclink.A_CLOSED), pclink.A_NORMAL | pclink.A_CLOSED)
        self.assertFalse(hello[24] & pclink.A_DELETEABLE)  # locked
        self.assertEqual(splat[25:28], b"SEQ")
        self.assertFalse(splat[24] & pclink.A_CLOSED)

    def test_path_through_an_image_without_cd(self):
        c = self.connect()
        self.assertEqual(loaded(c.load(0, b"/HAND.D64/HELLO")), self.hand_content)
        lines = listing(c.load(0, b"$/HAND.D64/"))
        self.assertIn(b"HAND MADE", lines[0][1])

    def test_compat_read_inside(self):
        c = self.connect()
        c.status(b"CD:HAND.D64")
        r = c.cload(2, b"HELLO")
        self.assertEqual(r[:1], b"\0")
        self.assertIn(self.hand_content[:200], r)

    def test_nothing_can_be_written_inside(self):
        c = self.connect()
        c.status(b"CD:HAND.D64")
        wp = 0x80 | pclink.ER_WRITE_PROTECT_ON
        self.assertEqual(c.save(1, b"NEW", b"x" * 300)[0], wp)
        self.assertEqual(self.text(c.status())[:2], b"26")
        self.assertEqual(c.save(1, b"@:HELLO", b"x" * 300)[0], wp)
        self.assertEqual(self.text(c.status(b"S:SPLAT"))[:2], b"26")
        self.assertEqual(self.text(c.status(b"MD:NEWDIR"))[:2], b"26")
        self.assertEqual(c.copen(3, b"HELLO,P,A"), b"\x06")  # compat append refused
        c.status(b"CD:_")
        c.status(b"RD:HAND.D64")  # an image is never removed as a folder
        self.assertEqual(c.load(0, b"/HAND.D64/HELLO")[0], 0x80)
        self.assertEqual(self.snapshot(), self.before)

    def test_read_only_share_still_reads_images(self):
        c = self.connect(writable=False)
        self.assertEqual(loaded(c.load(0, b"/HAND.D64/HELLO")), self.hand_content)

    def test_log_names_the_file_inside(self):
        c = self.connect()
        c.load(0, b"/HAND.D64/HELLO")
        self.assertIn("PCLink: load partition 1/hand.d64/hello", self.servers[0].lines)

    # --- images made by c1541 -----------------------------------------------------------

    @unittest.skipUnless(C1541, "VICE's c1541 is not installed")
    def test_c1541_images(self):
        c = self.connect()
        for kind, free in (("D64", 664 - (1 + 41 + 6)), ("D81", 3160 - (1 + 41 + 6))):
            self.assertEqual(self.text(c.status(b"CD:GAMES." + kind.encode()))[:2], b"00", kind)
            lines = listing(c.load(0, b"$"))
            self.assertEqual(lines[0][1], b'\x12"PC DISK         " PD 2A'
                             if kind == "D64" else b'\x12"PC DISK         " PD 3D', kind)
            self.assertEqual([(n, t.split(b'"')[1], t.split(b'"')[2].strip()) for n, t in lines[1:-1]],
                             [(1, b"ONE", b"PRG"), (41, b"BIG", b"PRG"), (6, b"TEXT", b"SEQ")], kind)
            self.assertEqual(lines[-1], (free, b"BLOCKS FREE.             "), kind)
            for name, content in self.files.items():
                self.assertEqual(loaded(c.load(0, name.encode())), content, (kind, name))
            self.assertEqual(c.load(0, b"TEXT,S")[0], 0x80)
            self.assertEqual(c.load(0, b"TEXT,P")[0], 0x80 | pclink.ER_FILE_NOT_FOUND)
            c.status(b"CD:_")


if __name__ == "__main__":
    unittest.main()
