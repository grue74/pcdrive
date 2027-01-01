#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for hdd_copy.py: files between the PC and an IDE64 disk image. Every
changed disk is checked with cfs_fsck.py.

    python test_hdd_copy.py
"""

import hashlib
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import cfs_fsck  # noqa: E402
import cfs_image  # noqa: E402
import hdd_copy  # noqa: E402
from test_cfs_image import CfsBuilder, demo_image, pattern, read  # noqa: E402
from test_pclink import remove_tree  # noqa: E402

WHEN = time.mktime((2020, 5, 17, 13, 45, 30, 0, 0, -1))


class Names(unittest.TestCase):
    def test_to_the_disk(self):
        for name, want in (("game.prg", (b"GAME", b"PRG")), ("GAME.PRG", (b"\xc7\xc1\xcd\xc5", b"PRG")),
                           ("readme", (b"README", b"")), ("a.b.seq", (b"A.B", b"SEQ")),
                           ("x.rel", (b"X.REL", b"PRG")), ("x.d64", (b"X", b"D64"))):
            self.assertEqual(hdd_copy.disk_name(name), want)
        self.assertEqual(hdd_copy.disk_name("GAME.PRG", plain=True), (b"GAME", b"PRG"))
        self.assertEqual(hdd_copy.disk_name("v1.2", folder=True), (b"V1.2", b"DIR"))
        self.assertLessEqual(len(hdd_copy.disk_name("a very long name indeed.prg")[0]), 16)

    def test_every_disk_name_comes_back(self):
        for c in range(1, 256):
            if c in b"*?:=,":
                continue
            for name in (bytes([c]), b"A" + bytes([c]), bytes([c]) + b"A"):
                pc = hdd_copy.pc_name(name, b"PRG", windows=True)
                self.assertFalse(set(pc) & set('<>:"/\\|?*'), pc)
                self.assertEqual(hdd_copy.disk_name(pc), (name, b"PRG"))
                pc = hdd_copy.pc_name(name, windows=True)
                self.assertNotIn(pc[-1], " .")
                self.assertEqual(hdd_copy.disk_name(pc, folder=True)[0], name)

    def test_windows_device_names(self):
        pc = hdd_copy.pc_name(b"CON", b"PRG", windows=True)
        self.assertNotEqual(pc, "con.prg")
        self.assertEqual(hdd_copy.disk_name(pc), (b"CON", b"PRG"))


class Copying(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="hddcopy-")
        self.path = os.path.join(self.tmp, "ide64.hdd")
        self.contents, self.free = demo_image(self.path)
        self.disk = hdd_copy.Disk(self.path)
        self.pc = os.path.join(self.tmp, "pc")
        self.out = os.path.join(self.tmp, "out")
        os.mkdir(self.pc)
        os.mkdir(self.out)
        self.lines = []

    def tearDown(self):
        self.disk.close()
        found = [x.message for x in cfs_fsck.Fsck(self.path).run() if x.level != "INFO"]
        remove_tree(self.tmp)
        self.assertEqual(found, [])

    def job(self, **options):
        return hdd_copy.Job(self.disk, log=self.lines.append, **options)

    def put(self, name, data):
        path = os.path.join(self.pc, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        os.utime(path, (WHEN, WHEN))
        return path

    def entry(self, name, place=(), ftype=None):
        return hdd_copy.find(self.disk.folder(place), name, ftype)

    def data(self, name, place=()):
        return self.disk.folder(place).open(self.entry(name, place).index).read_all()

    def free_now(self):
        return cfs_image.Image(self.path).root().blocks_free()

    def test_there_and_back(self):
        files = {"tree/a.prg": pattern(70000, 1), "tree/Empty.seq": b"",
                 "tree/deep/er/b.dat": pattern(1234567, 2), "tree/deep/c.usr": b"x" * 512}
        for name, data in files.items():
            self.put(name, data)
        job = self.job()
        self.assertTrue(job.copy_in([os.path.join(self.pc, "tree")], (b"SUB",)))
        self.assertEqual((job.files, job.errors, job.skipped), (4, 0, 0), self.lines)
        self.assertEqual(self.data(b"B", (b"SUB", b"TREE", b"DEEP", b"ER")),
                         files["tree/deep/er/b.dat"])
        self.assertEqual(self.entry(b"A", (b"SUB", b"TREE")).mtime, int(WHEN))
        job = self.job()
        job.copy_out((b"SUB",), [self.entry(b"TREE", (b"SUB",)).index], self.out)
        self.assertEqual((job.files, job.errors), (4, 0), self.lines)
        for name, data in files.items():
            path = os.path.join(self.out, *name.split("/"))
            self.assertEqual(read(path), data)
            self.assertEqual(int(os.path.getmtime(path)), int(WHEN))
        job = self.job()
        job.remove((b"SUB",), [self.entry(b"TREE", (b"SUB",)).index])
        self.assertEqual((job.files, job.errors), (4, 0), self.lines)
        self.assertEqual(self.free_now(), self.free)

    def test_everything_out(self):
        job = self.job()
        job.copy_out((), [e.index for e in self.disk.folder(()).entries()
                          if e.name != b"%DELETED  FILES%"], self.out)
        self.assertEqual((job.files, job.errors, job.skipped), (len(self.contents), 0, 2),
                         self.lines)  # the REL file and the link are skipped
        for name, data in self.contents.items():
            folder = os.path.join(self.out, "sub") if name == b"INNER" else self.out
            found = [n for n in os.listdir(folder)
                     if n.rsplit(".", 1)[0] == name.decode().lower()]
            self.assertEqual(len(found), 1, name)
            self.assertEqual(read(os.path.join(folder, found[0])), data)

    def test_replace_or_not(self):
        path = self.put("file03.prg", b"new")
        job = self.job(ask=lambda name: "no")
        job.copy_in([path], ())
        self.assertEqual((job.files, job.skipped), (0, 1))
        self.assertEqual(self.data(b"FILE03"), self.contents[b"FILE03"])
        self.job(ask=lambda name: "yes").copy_in([path], ())
        self.assertEqual(self.data(b"FILE03"), b"new")
        self.assertIsNone(self.entry(hdd_copy.TEMP_NAME))
        # and on the PC
        index = self.entry(b"FILE03").index
        old = os.path.join(self.out, "file03.prg")
        with open(old, "wb") as f:
            f.write(b"old")
        self.job(ask=lambda name: "none").copy_out((), [index], self.out)
        self.assertEqual(read(old), b"old")
        self.job(ask=lambda name: "all").copy_out((), [index], self.out)
        self.assertEqual(read(old), b"new")
        self.assertEqual(os.listdir(self.out), ["file03.prg"])

    def test_locked_file_stays(self):
        job = self.job(ask=lambda name: "yes")
        job.copy_in([self.put("locked.prg", b"new")], ())
        self.assertEqual((job.files, job.errors), (0, 1))
        self.assertEqual(self.data(b"LOCKED"), b"abc")

    def test_cancel_leaves_the_old_file(self):
        job = self.job(ask=lambda name: "yes")
        job.progress = lambda name, done: job.cancel.set()
        self.assertFalse(job.copy_in([self.put("file03.prg", pattern(300000, 5))], ()))
        self.assertEqual(self.data(b"FILE03"), self.contents[b"FILE03"])
        self.assertEqual(self.free_now(), self.free)
        job = self.job()
        job.progress = lambda name, done: job.cancel.set()
        self.assertFalse(job.copy_out((), [self.entry(b"BIG").index], self.out))
        self.assertEqual(os.listdir(self.out), [])

    def test_full_disk(self):
        job = self.job()
        job.copy_in([self.put("huge.bin", bytes(9 << 20)), self.put("small.bin", b"fits")], ())
        self.assertEqual((job.files, job.errors), (1, 1))
        self.assertIn("no room", self.lines[0])
        self.assertEqual(self.data(b"SMALL"), b"fits")

    def test_long_names_that_become_the_same(self):
        paths = [self.put("%s.prg" % n, n.encode()) for n in ("same", "Same2")]
        long = [self.put("%s/x.prg" % d, d.encode()) for d in ("d1", "d2")]
        job = self.job()
        job.copy_in(paths + long, ())  # x.prg twice, from two folders
        self.assertEqual((job.files, job.errors, job.skipped), (4, 0, 0), self.lines)
        self.assertEqual(self.data(b"X"), b"d1")
        self.assertEqual(self.data(b"X-1"), b"d2")

    def test_names_only_the_c64_tells_apart(self):
        folder = self.disk.folder(())
        for name, data in ((b"\xc1BC", b"1"), (b"ABC", b"2")):
            f = folder.create(name, b"PRG")
            f.write(0, data)
            f.close()
        self.disk.release()
        job = self.job()
        job.copy_out((), [self.entry(n).index for n in (b"\xc1BC", b"ABC")], self.out)
        self.assertEqual(job.files, 2)
        self.assertEqual(sorted(read(os.path.join(self.out, n)) for n in os.listdir(self.out)),
                         [b"1", b"2"])

    def test_the_image_itself(self):
        job = self.job()
        job.copy_in([self.path], ())
        self.assertEqual((job.files, job.skipped), (0, 1))
        self.job().copy_in([self.put("ide64.hdd", b"small")], ())
        job = self.job(ask=lambda name: "yes")
        job.copy_out((), [self.entry(b"IDE64").index], self.tmp)
        self.assertEqual((job.files, job.skipped), (0, 1))

    def test_change_from_outside_is_seen(self):
        self.disk.folder(())
        other = cfs_image.Image(self.path)
        other.root().mkdir(b"OUTSIDE")
        other.close()
        os.utime(self.path)
        self.assertIsNotNone(self.entry(b"OUTSIDE"))

    def test_no_extension_is_no_type(self):
        # beside a PRG of the same name, as on real disks (plugins/d81 and d81.prg)
        paths = [self.put(n, n.encode()) for n in ("d81", "d81.prg", "v1.2.seq")]
        job = self.job()
        job.copy_in(paths, ())
        self.assertEqual((job.files, job.errors), (3, 0), self.lines)
        folder = self.disk.folder(())
        for ftype, data in ((b"", b"d81"), (b"PRG", b"d81.prg")):
            e = self.entry(b"D81", ftype=ftype)
            self.assertEqual(folder.open(e.index).read_all(), data)
        job = self.job(ask=lambda name: "yes")
        job.copy_in([self.put("d81", b"again")], ())
        self.assertEqual((job.files, job.errors), (1, 0), self.lines)
        self.job().copy_out((), [e.index for e in self.disk.folder(()).entries()
                                 if e.name in (b"D81", b"V1.2")], self.out)
        self.assertEqual(sorted(os.listdir(self.out)), ["d81", "d81.prg", "v1.2.seq"])
        self.assertEqual(read(os.path.join(self.out, "d81")), b"again")

    def test_big_folders_are_split(self):
        names = ["a%03d.prg" % i for i in range(45)] + ["7up.prg", "#1.prg", "Bee.prg", "b.seq"]
        for name in names:
            self.put("many/" + name, name.encode())
        self.put("many/a/real.prg", b"a real folder a")
        job = self.job(split=40)
        for _ in range(2):  # a second time goes to the same places
            job = self.job(split=40, ask=lambda name: "yes")
            job.copy_in([os.path.join(self.pc, "many")], ())
            self.assertEqual((job.files, job.errors, job.skipped), (50, 0, 0), self.lines)
        here = {e.name: hdd_copy.sub_folder(self.disk.folder((b"MANY",)), e)
                for e in self.disk.folder((b"MANY",)).entries()}
        self.assertEqual({n: len(list(f.entries())) for n, f in here.items()},
                         {b"A": 1, b"\xc1": 40, b"\xc1-2": 5, b"\xc2": 2, b"0-9": 1,
                          b"\xcd\xc9\xd3\xc3": 1})
        self.assertEqual(self.data(b"REAL", (b"MANY", b"A")), b"a real folder a")

    def test_song_lengths(self):
        def sid(magic, version, start, fill):
            return (magic + bytes([0, version]) + bytes(8) + bytes([0, 3, 0, start])
                    + bytes(104) + b"\0\0" + bytes([fill]) * 300)
        sids = {"a": sid(b"PSID", 2, 2, 1), "b": sid(b"RSID", 2, 0, 2), "two": sid(b"PSID", 3, 1, 3),
                "old": sid(b"PSID", 1, 1, 4), "unknown": sid(b"PSID", 2, 1, 5)}
        for name, data in sids.items():
            self.put("hvsc/MUSICIANS/X/%s.sid" % name, data)
        times = {"a": "0:09 12:34.567 1:00", "b": "6:31", "two": "1:11", "old": "2:22"}
        self.put("hvsc/DOCUMENTS/Songlengths.md5", "".join(
            ["[Database]\n"] + ["; /%s\n%s=%s\n" % (n, hashlib.md5(sids[n]).hexdigest(), t)
                                for n, t in times.items()]).encode())
        music = os.path.join(self.pc, "hvsc", "MUSICIANS")  # the list is beside it
        job = self.job(song_lengths=True)
        job.copy_in([music], ())
        self.assertEqual((job.files, job.errors, job.timed, job.untimed), (5, 0, 2, 1), self.lines)
        place = tuple(hdd_copy.disk_name(n, folder=True)[0] for n in ("MUSICIANS", "X"))
        want = dict(sids, a=sids["a"][:122] + b"\x34\x12" + sids["a"][124:],
                    b=sids["b"][:122] + b"\x31\x06" + sids["b"][124:])
        for name, data in want.items():
            self.assertEqual(self.data(name.upper().encode(), place), data, name)
        self.job(ask=lambda name: "yes").copy_in([music], ())  # not asked for: as they are
        for name, data in sids.items():
            self.assertEqual(self.data(name.upper().encode(), place), data, name)
        self.lines.clear()
        job = self.job(song_lengths=True)
        job.copy_in([self.put("loose.sid", sids["a"]), self.put("loose2.sid", sids["b"])], ())
        self.assertEqual((job.files, job.errors, job.timed), (2, 0, 0))
        self.assertEqual(len(self.lines), 1, self.lines)  # said once
        self.assertEqual(self.data(b"LOOSE"), sids["a"])

    def test_image_can_be_moved_after_a_job(self):
        self.job().copy_out((), [self.entry(b"FILE03").index], self.out)
        os.rename(self.path, self.path + "x")  # no handle is left open
        os.rename(self.path + "x", self.path)

    def test_new_folder(self):
        self.job().make_folder((), "New One")
        self.assertTrue(self.entry(b"\xceEW \xcfNE").is_dir)


class Partitions(unittest.TestCase):
    def test_several_partitions(self):
        tmp = tempfile.mkdtemp(prefix="hddcopy-")
        try:
            path = os.path.join(tmp, "two.hdd")
            b = CfsBuilder(8192)
            for name, start, end in ((b"ONE", 64, 4000), (b"TWO", 4000, 8191)):
                root, deleted = b.add_partition(name, start, end)
                b.directory(deleted, b"%DELETED  FILES%", deleted, root, [], "deleted")
                b.directory(root, name, root, root,
                            [b.entry(b"%DELETED  FILES%", cfs_image.FTYPE_DIR, b"DIR",
                                     pointer=deleted, hidden=True, locked=True)], "root")
            b.save(path)
            pc = os.path.join(tmp, "a.prg")
            with open(pc, "wb") as f:
                f.write(b"hello")
            disk = hdd_copy.Disk(path)
            with self.assertRaises(cfs_image.CfsError):
                hdd_copy.Job(disk).copy_in([pc], ())
            job = hdd_copy.Job(disk)
            job.copy_in([pc], (1,))
            self.assertEqual(job.files, 1)
            self.assertEqual(disk.place_text((1,)), "/two")
            out = os.path.join(tmp, "out")
            os.mkdir(out)
            job = hdd_copy.Job(disk)
            job.copy_out((), [e.index for e in disk.folder(()).entries()], out)
            self.assertEqual((job.files, job.errors), (1, 0))
            self.assertEqual(read(os.path.join(out, "two", "a.prg")), b"hello")
            self.assertEqual(sorted(os.listdir(out)), ["one", "two"])
            self.assertEqual(os.listdir(os.path.join(out, "one")), [])
            disk.close()
            self.assertEqual([x.message for x in cfs_fsck.Fsck(path).run()
                              if x.level != "INFO"], [])
        finally:
            remove_tree(tmp)


if __name__ == "__main__":
    unittest.main()
