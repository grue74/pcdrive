#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for hdd_gui.py: the IDE64 ImageTool window. Needs a display (it opens a real
window); without one the tests are skipped.

    python test_hdd_gui.py
"""

import gc
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import tkinter as tk  # noqa: E402

import cfs_fsck  # noqa: E402
import cfs_image  # noqa: E402
import hdd_copy  # noqa: E402
import hdd_gui  # noqa: E402
from test_cfs_image import demo_image, read  # noqa: E402
from test_pclink import remove_tree  # noqa: E402


class Window(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest("no display: %s" % exc)
        self.tmp = tempfile.mkdtemp(prefix="hddgui-")
        self.image = os.path.join(self.tmp, "ide64.hdd")
        self.contents = demo_image(self.image)[0]
        self.pc = os.path.join(self.tmp, "pc")
        os.makedirs(os.path.join(self.pc, "folder"))
        for name in ("new.prg", "folder/inside.seq", "file03.prg"):
            with open(os.path.join(self.pc, name), "wb") as f:
                f.write(name.encode())
        self.settings = os.path.join(self.tmp, "settings", "hddcopy.json")
        self.errors = []
        patch = mock.patch.object(hdd_gui.messagebox, "showerror",
                                  lambda title, text, **kw: self.errors.append(text))
        patch.start()
        self.addCleanup(patch.stop)
        self.app = hdd_gui.App(self.root, self.settings, self.image)
        self.app.enter_pc(self.pc)

    def tearDown(self):
        if self.app.disk is not None:
            self.app.disk.close()
        try:
            self.root.after_cancel(self.app.timer)
            self.root.destroy()
        except tk.TclError:
            pass  # closed by the test
        self.app = self.root = None
        gc.collect()  # tkinter's objects must go in this thread, not in a later job's
        remove_tree(self.tmp)

    def select(self, pane, *names):
        items = [item for item, row in pane.rows.items() if row[1] in names]
        self.assertEqual(len(items), len(names))
        pane.tree.selection_set(items)

    def wait(self):
        end = time.time() + 20
        while self.app.job is not None:
            self.assertLess(time.time(), end, "the job didn't end")
            self.root.update()
            time.sleep(0.01)

    def names(self, pane):
        return [row[1] for row in pane.rows.values()]

    def test_copy_both_ways(self):
        app = self.app
        self.select(app.pc, "new.prg", "folder")
        app.copy_in()
        self.assertTrue(app.to_disk.instate(["disabled"]))
        self.wait()
        self.assertTrue(app.to_disk.instate(["!disabled"]))
        self.assertIn("new", self.names(app.hdd))
        app.enter_disk(next(r[0] for r in app.hdd.rows.values() if r[1] == "folder"))
        self.assertEqual(self.names(app.hdd), ["inside"])
        self.assertEqual(app.hdd.path.get(), "ide64.hdd:/folder")
        app.up_disk()
        self.select(app.hdd, "sub", "file07")
        app.copy_out()
        self.wait()
        self.assertEqual(read(os.path.join(self.pc, "sub", "inner.prg")), self.contents[b"INNER"])
        self.assertIn("file07.prg", self.names(app.pc))
        self.assertEqual(self.errors, [])

    def test_replace_question(self):
        app = self.app
        self.select(app.pc, "file03.prg")

        def press():
            box = next(w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel))
            row = box.winfo_children()[1]
            row.winfo_children()[0].invoke()

        self.root.after(600, press)
        app.copy_in()
        self.wait()
        disk = hdd_copy.Disk(self.image)
        folder = disk.folder(())
        entry = hdd_copy.find(folder, b"FILE03", b"PRG")
        self.assertEqual(folder.open(entry.index).read_all(), b"file03.prg")
        disk.close()

    def test_new_folder_and_delete(self):
        app = self.app
        with mock.patch.object(hdd_gui.simpledialog, "askstring", lambda *a, **k: "made"):
            app.make_folder()
        self.wait()
        self.select(app.hdd, "made", "big")
        with mock.patch.object(hdd_gui.messagebox, "askyesno", lambda *a, **k: True):
            app.remove()
        self.wait()
        self.assertFalse({"made", "big"} & set(self.names(app.hdd)))

    def damage(self):
        """Marks a sector in use as free: the next save would overwrite it."""
        image = cfs_image.Image(self.image)
        part = image.partitions[0]
        bitmap, bit = image._bitmap_of(part, part.root)
        raw = bytearray(image.sector(bitmap))
        raw[bit >> 3] |= 0x80 >> (bit & 7)
        image.write_sector(bitmap, raw)
        image.close()

    def check(self):
        self.app.check_disk()
        self.wait()
        return self.app.checker

    def problems(self, path):
        return [x for x in cfs_fsck.Fsck(path).run() if x.level != "INFO"]

    def test_check_a_good_disk(self):
        window = self.check()
        text = window.text.get("1.0", "end")
        self.assertIn("0 errors, 0 warnings", text)
        self.assertIn("nothing to repair", text)
        self.assertTrue(window.buttons["repair"].instate(["disabled"]))
        window.layout.set(True)
        window.show()
        self.assertIn("free space:", window.text.get("1.0", "end"))
        log = os.path.join(self.tmp, "log.txt")
        with mock.patch.object(hdd_gui.filedialog, "asksaveasfilename", lambda **kw: log):
            window.save()
        self.assertIn(b"free space:", read(log))
        window.close()

    def test_repair_a_copy_then_the_disk(self):
        self.damage()
        window = self.check()
        text = window.text.get("1.0", "end")
        self.assertIn("marked free", text)
        self.assertIn("What a repair would do:", text)
        before, copy = read(self.image), os.path.join(self.tmp, "copy.hdd")
        with mock.patch.object(hdd_gui.filedialog, "asksaveasfilename", lambda **kw: copy):
            window.repair_copy()
        self.wait()
        self.assertEqual(self.problems(copy), [])
        self.assertEqual(read(self.image), before)
        self.assertIn("1 repairs made", window.text.get("1.0", "end"))
        window.check()
        self.wait()
        with mock.patch.object(hdd_gui.messagebox, "askyesno", lambda *a, **k: False):
            window.repair_disk()
        self.assertEqual(read(self.image), before)
        with mock.patch.object(hdd_gui.messagebox, "askyesno", lambda *a, **k: True):
            window.repair_disk()
        self.wait()
        self.assertEqual(self.problems(self.image), [])
        self.assertIn("nothing to repair", window.text.get("1.0", "end"))
        self.assertIn("file03", self.names(self.app.hdd))  # the disk is open as before
        window.close()
        self.assertEqual(self.errors, [])

    def test_cancelled_copy_is_removed(self):
        self.damage()
        window = self.check()
        copy = os.path.join(self.tmp, "copy.hdd")
        with mock.patch.object(hdd_gui.filedialog, "asksaveasfilename", lambda **kw: copy), \
                mock.patch.object(hdd_gui.hdd_check, "CHUNK", 4096):
            window.repair_copy()
            self.app.cancel()
            self.wait()
        self.assertFalse(os.path.exists(copy))
        window.close()

    def test_copy_that_cannot_be_written(self):
        self.damage()
        window = self.check()
        copy = os.path.join(self.tmp, "folder.hdd")
        os.makedirs(copy)
        with mock.patch.object(hdd_gui.filedialog, "asksaveasfilename", lambda **kw: copy):
            window.repair_copy()
        self.wait()
        self.assertTrue(os.path.isdir(copy))
        self.assertIn("Error:", window.text.get("1.0", "end"))
        window.close()

    def test_settings_of_hdd_copy_are_taken_over(self):
        folder = os.path.join(self.tmp, "old")
        hdd_gui.save_settings(os.path.join(folder, "hddcopy.json"), {"image": "x.hdd"})
        self.assertEqual(hdd_gui.load_settings(os.path.join(folder, "ide64imagetool.json"))["image"],
                         "x.hdd")

    def test_not_a_disk(self):
        self.app.open_disk(os.path.join(self.pc, "new.prg"))
        self.assertEqual(len(self.errors), 1)
        self.assertIsNotNone(self.app.disk)  # the one before stays open

    def test_settings_are_kept(self):
        self.assertFalse(self.app.song_lengths.get())  # off until it is ticked
        self.app.plain.set(True)
        self.app.song_lengths.set(True)
        self.app.close()
        saved = hdd_gui.load_settings(self.settings)
        self.assertEqual((saved["image"], saved["folder"], saved["plain"]),
                         (self.image, self.pc, True))
        self.assertTrue(saved["song_lengths"])


if __name__ == "__main__":
    unittest.main()
