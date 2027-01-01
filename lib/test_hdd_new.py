# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests of making new disks: python test_hdd_new.py"""

import gc
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cfs_fsck  # noqa: E402
import cfs_image  # noqa: E402
import hdd_copy  # noqa: E402
import hdd_new  # noqa: E402
from test_pclink import remove_tree  # noqa: E402

MB = 2048  # in sectors


class NewDisks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="imagetool-")
        self.addCleanup(remove_tree, self.tmp)
        self.path = os.path.join(self.tmp, "new.hdd")
        self.lines = []

    def make(self, total, wanted):
        job = hdd_new.NewDiskJob(None, log=self.lines.append)
        job.make(self.path, total, b"DISK", hdd_new.split_disk(total, wanted))
        return job

    def test_made_as_idedos_makes_it(self):
        """The sectors of an 8 MB disk made by CFSfdisk (partition from sector 128)."""
        made = hdd_new.format_sectors(16384, b"IDEDOS DISKLABEL", [(b"", 128, 16383)])
        self.assertEqual(sorted(made), [0, 1, 128, 130, 131, 4224, 8320, 12416, 16383])
        self.assertEqual(made[0][:0x30], bytes.fromhex("0000000040004000") + b"C64 CFS V 0.11B "
                         + bytes.fromhex("4000000140003fff") + b"IDEDOS DISKLABEL")
        self.assertEqual(made[1][:0x20], bytes(16) + bytes.fromhex("d000008050003fff4000008240000083"))
        self.assertEqual(made[1], made[16383])
        self.assertEqual(made[128], b"\x0f" + b"\xff" * 511)
        self.assertEqual(made[4224], b"\x3f" + b"\xff" * 511)
        self.assertEqual(made[12416], b"\x3f" + b"\xff" * 494 + b"\xfe" + bytes(16))
        self.assertEqual(made[130][:0x20], b"%DELETED  FILES%"
                         + bytes.fromhex("c0000082c00000832b44495200000000"))
        self.assertEqual(made[131][:0x40], b" " * 16
                         + bytes.fromhex("c0000083c00000833b44495200000000") + b"%DELETED  FILES%"
                         + bytes.fromhex("00000000c0000082ab44495200000000"))

    def test_partitions_work(self):
        job = self.make(40 * MB, [(b"MAIN", None), (b"HVSC", 20 * MB), (b"\xc7AMES", None)])
        self.assertEqual(job.path, self.path)
        self.assertEqual(os.path.getsize(self.path), 40 << 20)
        source = os.path.join(self.tmp, "file.prg")
        with open(source, "wb") as f:
            f.write(bytes(range(256)) * 9000)
        disk = hdd_copy.Disk(self.path)
        self.assertEqual([p.name for p in disk.image().partitions], [b"MAIN", b"HVSC", b"\xc7AMES"])
        sizes = [p.end - p.start for p in disk.image().partitions]
        self.assertEqual(sizes[1], 20 * MB)
        self.assertLess(abs(sizes[0] - sizes[2]), 2)
        self.assertEqual(disk.image().partitions[2].end, 40 * MB - 1)
        for n in range(3):
            copy = hdd_copy.Job(disk, log=self.lines.append)
            copy.copy_in([source], (n,))
            self.assertEqual((copy.files, copy.errors), (1, 0))
        disk.close()
        f = cfs_fsck.Fsck(self.path)
        self.assertEqual([str(x) for x in f.run()], [])

    def test_every_group_size_checks_clean(self):
        for total in (4 * MB, 8192 + 3, 8192 + 4, 8192 + 7, 8192 + 11, 12288, 20 * MB + 5):
            self.make(total, [(b"MAIN", None)])
            self.assertEqual([str(x) for x in cfs_fsck.Fsck(self.path).run()], [], total)

    def test_sizes(self):
        for wanted in ([], [(b"A", None)] * 17, [(b"A", 9 * MB)], [(b"A", 8 * MB - 1024), (b"B", None)],
                       [(b"A", 100)]):
            self.assertRaises(cfs_image.CfsError, hdd_new.split_disk, 8 * MB, wanted)
        for name, size in hdd_new.SIZES:
            self.assertEqual(size % (1 << 20), 0)
            last = hdd_new.split_disk(size // 512, [(b"A", None)])[0][2]
            self.assertEqual(last, size // 512 - 1)

    def test_cancel_keeps_the_old_file(self):
        with open(self.path, "wb") as f:
            f.write(b"an older file")
        job = hdd_new.NewDiskJob(None, log=self.lines.append)
        job.progress = lambda name, done: job.cancel.set()
        job.make(self.path, 20 * MB, b"", hdd_new.split_disk(20 * MB, [(b"A", None)]))
        self.assertIsNone(job.path)
        self.assertEqual(os.listdir(self.tmp), ["new.hdd"])
        self.assertEqual(os.path.getsize(self.path), 13)

    def test_the_window(self):
        try:
            import tkinter as tk
            import hdd_gui
            root = tk.Tk()
        except (ImportError, tk.TclError):
            self.skipTest("no display")
        self.addCleanup(gc.collect)
        app = hdd_gui.App(root, os.path.join(self.tmp, "s", "x.json"), None)
        seen = []

        def drive(window):
            seen.append(window.fits.cget("text"))
            window.size.set("256 MB card")
            seen.append(window.fits.cget("text"))
            window.size.set(hdd_new.OTHER)
            seen.append(window.message.cget("text"))
            window.other.set("12")
            window.parts[1][0].set("games")
            window.parts[1][1].set("5")
            window.button.invoke()

        make = hdd_new.NewDiskWindow

        def opened(*args):
            window = make(*args)
            root.after(50, drive, window)
            return window

        with mock.patch.object(hdd_new, "NewDiskWindow", opened), \
                mock.patch.object(hdd_new.filedialog, "asksaveasfilename", lambda **kw: self.path):
            app.new_disk()
        end = time.time() + 20
        while app.job is not None and time.time() < end:
            root.update()
            time.sleep(0.01)
        self.assertIn("holds them: 1 GB card", seen[0])
        self.assertIn("to spare", seen[0])
        self.assertIn("too small", seen[1])
        self.assertIn("give the size", seen[2])
        self.assertEqual(os.path.getsize(self.path), 12 << 20)
        self.assertEqual([r[1] for r in app.hdd.rows.values()], ["games", "main"])
        app.close()


if __name__ == "__main__":
    unittest.main()
