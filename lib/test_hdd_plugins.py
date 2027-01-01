# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests of putting the file manager plugins on a disk: python test_hdd_plugins.py"""

import gc
import os
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cfs_fsck  # noqa: E402
import functionkeys as fk  # noqa: E402
import hdd_copy  # noqa: E402
import hdd_plugins  # noqa: E402
from test_cfs_image import demo_image  # noqa: E402
from test_pclink import remove_tree  # noqa: E402

PRG = b"\x00\x10" + b"\x4c" * 600


class Plugins(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="imagetool-")
        self.addCleanup(remove_tree, self.tmp)
        self.image = os.path.join(self.tmp, "ide64.hdd")
        demo_image(self.image)
        self.backups = os.path.join(self.tmp, "replaced")
        self.lines = []
        self.disk = hdd_copy.Disk(self.image)
        self.addCleanup(lambda: self.disk.close())

    def pc(self, name, data):
        path = os.path.join(self.tmp, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def put(self, files):
        job = hdd_plugins.PluginJob(self.disk, log=self.lines.append)
        job.put(files, self.backups)
        return job

    def read(self, *path):
        *folders, (name, ftype) = path
        folder = self.disk.folder(tuple(folders))
        e = hdd_copy.find(folder, name, ftype)
        return None if e is None else folder.open(e.index).read_all()

    def saved(self):
        out = {}
        for at, _, names in os.walk(self.backups):
            for name in names:
                path = os.path.join(at, name)
                with open(path, "rb") as f:
                    short = os.path.relpath(path, self.backups).split(os.sep, 1)[1]
                    out[short.replace(os.sep, "/")] = f.read()
        return out

    def test_empty_disk_then_again(self):
        files = {"man,usr": b"config", "plugins/sid,prg": PRG, "plugins/registry/sid,seq": b"KEY 3\r",
                 "plugins/docs/sid plugin,txt": b"doc"}
        job = self.put(files)
        self.assertEqual((job.files, job.same, job.errors, job.replaced), (4, 0, 0, 0))
        self.assertEqual(self.read((b"MAN", b"USR")), b"config")
        self.assertEqual(self.read(b"PLUGINS", (b"SID", b"PRG")), PRG)
        self.assertEqual(self.read(b"PLUGINS", b"REGISTRY", (b"SID", b"SEQ")), b"KEY 3\r")
        self.assertEqual(self.read(b"PLUGINS", b"DOCS", (b"SID PLUGIN", b"TXT")), b"doc")
        job = self.put(files)
        self.assertEqual((job.files, job.same), (0, 4))
        self.assertFalse(os.path.exists(self.backups))  # nothing was replaced

    def test_the_old_ones_are_saved(self):
        self.put({"man,usr": b"my own config", "boot,prg": b"my boot", "plugins/sid,prg": b"old sid",
                  "plugins/other,prg": b"stays"})
        # VD64 without a type: IDEDOS could start it instead of the new one
        hdd_copy.Job(self.disk).copy_in([self.pc("x/vd64", b"old vd64")], (b"PLUGINS",))
        job = self.put({"man,usr": b"new config", "plugins/sid,prg": PRG, "plugins/vd64,prg": PRG})
        self.assertEqual((job.files, job.replaced, job.errors), (3, 3, 0), self.lines)
        self.assertEqual(self.saved(), {"man.usr": b"my own config", "plugins/sid.prg": b"old sid",
                                        "plugins/vd64": b"old vd64"})
        self.assertEqual(self.read((b"MAN", b"USR")), b"new config")
        self.assertEqual(self.read((b"BOOT", b"PRG")), b"my boot")
        self.assertEqual(self.read(b"PLUGINS", (b"OTHER", b"PRG")), b"stays")
        self.assertEqual(self.read(b"PLUGINS", (b"VD64", b"PRG")), PRG)
        self.assertIsNone(self.read(b"PLUGINS", (b"VD64", b"")))
        self.disk.close()
        self.assertEqual([str(x) for x in cfs_fsck.Fsck(self.image).run() if x.level != "INFO"], [])

    def test_no_backup_no_change(self):
        self.put({"man,usr": b"my own config"})
        self.pc("replaced", b"a file in the way of the folder")
        job = hdd_plugins.PluginJob(self.disk, log=self.lines.append)
        self.assertRaises(OSError, job.put, {"man,usr": b"new", "plugins/sid,prg": PRG}, self.backups)
        self.assertEqual(self.read((b"MAN", b"USR")), b"my own config")
        self.assertNotIn(b"PLUGINS", [e.name for e in self.disk.folder(()).entries()])

    def test_cancel_keeps_the_config(self):
        """MAN,USR comes last: it never names plugins that aren't there."""
        self.put({"man,usr": b"my own config"})
        job = hdd_plugins.PluginJob(self.disk, log=self.lines.append)
        job.progress = lambda name, done: job.cancel.set()
        self.assertFalse(job.put({"man,usr": b"new", "plugins/a,prg": PRG, "plugins/b,prg": PRG},
                                 self.backups))
        self.assertEqual(self.read((b"MAN", b"USR")), b"my own config")

    def test_bundled_plugins_come_once(self):
        folder = os.path.join(self.tmp, "new")
        hdd_plugins.add_bundled(folder)
        names = os.listdir(os.path.join(folder, "plugins"))
        self.assertTrue(names and all(n.endswith(".zip") for n in names))
        self.assertIn("hex", [r.id for r in hdd_plugins.core.Project(folder).releases])
        for name in names:
            os.remove(os.path.join(folder, "plugins", name))
        hdd_plugins.add_bundled(folder)  # the user deleted them: they stay away
        self.assertEqual(os.listdir(os.path.join(folder, "plugins")), [])

    def test_the_windows(self):
        try:
            import tkinter as tk
            import hdd_gui
            import keysgui
            import plugingui
            root = tk.Tk()
        except (ImportError, tk.TclError):
            self.skipTest("no display")
        self.addCleanup(gc.collect)
        folder = os.path.join(self.tmp, "plugin folder")
        os.makedirs(os.path.join(folder, "plugins"))
        with zipfile.ZipFile(os.path.join(folder, "plugins", "HVSID_player_v5e.zip"), "w") as z:
            z.writestr("sid v5e", PRG)
        self.put({"man,usr": b"my own config", "boot,prg": fk.make_boot([("LIST", True)] * 8)})
        self.disk.close()
        settings = os.path.join(self.tmp, "s", "x.json")
        app = hdd_gui.App(root, settings, self.image)
        self.disk = app.disk
        app.settings["plugins_folder"] = folder
        shown = []

        def say(kind, answer):
            return mock.patch.object(hdd_plugins.messagebox, kind,
                                     lambda title, text, **kw: shown.append(text) or answer)

        def wait():
            end = time.time() + 20
            while app.job is not None and time.time() < end:
                root.update()
                time.sleep(0.01)

        with mock.patch.object(plugingui.core, "list_downloads", lambda: []), \
                say("askokcancel", True), say("showinfo", None), say("showerror", None):
            app.open_plugins()
            window = app.plugins
            window.put_button.invoke()
            wait()
            self.assertIn("MAN,USR", shown[0])
            self.assertIn("Done: ", shown[1])
            self.assertEqual(self.saved(), {})  # those are in the plugin folder's own "replaced"
            self.backups = os.path.join(folder, "replaced")
            self.assertEqual(self.saved(), {"man.usr": b"my own config"})
            self.assertEqual(self.read((b"MAN", b"USR")), window.result.man_usr)
            self.assertEqual(self.read(b"PLUGINS", (b"SID", b"PRG")), PRG)
            keys = window.function_keys()
            self.assertIsInstance(keys, keysgui.KeysWindow)
            keys.read_disk()
            self.assertEqual(keys.keys(), [("LIST", True)] * 8)
            keys.texts[0].set("RUN")
            keys.put_button.invoke()
            wait()
            self.assertEqual(fk.read_boot(self.read((b"BOOT", b"PRG")))[0][0], ("RUN", True))
            keys.close()
            app.disk.close()
            app.disk = None
            del shown[:]
            window.put_button.invoke()
            self.assertIn("No disk is open", shown[0])
            app.close()
        self.assertEqual(hdd_gui.load_settings(settings)["plugins_folder"], folder)


if __name__ == "__main__":
    unittest.main()
