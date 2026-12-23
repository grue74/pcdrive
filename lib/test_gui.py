#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for pcdrive_gui.py: the window serves an Ultimate and an IDE64 at once.

An Ultimate is played by pcdrive_client.Client, the machine an IDE64 is in by the
fake FT245 end of test_pclink.py. Needs a display (it opens a real window); without
one the tests are skipped.

    python test_gui.py
"""

import gc
import os
import shutil
import socket
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import tkinter as tk  # noqa: E402

import pcdrive_gui as gui  # noqa: E402
from pcdrive_client import Client  # noqa: E402
from test_pclink import Listener  # noqa: E402


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class StorePythonSettings(unittest.TestCase):
    """Settings a Microsoft Store Python saved in its own package folder."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pcdrive_store_")
        self.env = {k: os.environ.get(k) for k in ("APPDATA", "LOCALAPPDATA")}
        os.environ["APPDATA"] = os.path.join(self.tmp, "Roaming")
        os.environ["LOCALAPPDATA"] = os.path.join(self.tmp, "Local")
        self.path = os.path.join(os.environ["APPDATA"], "PCDrive", "pcdrive.json")

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def store_copy(self, version, share, age=0):
        folder = os.path.join(os.environ["LOCALAPPDATA"], "Packages",
                              "PythonSoftwareFoundation.Python.%s_qbz5n2kfra8p0" % version,
                              "LocalCache", "Roaming", "PCDrive")
        os.makedirs(folder)
        path = os.path.join(folder, "pcdrive.json")
        settings = gui.default_settings()
        settings["shares"] = [{"name": share, "folder": self.tmp, "writable": True}]
        gui.save_settings(path, settings)
        t = time.time() - age
        os.utime(path, (t, t))
        return path

    @unittest.skipUnless(os.name == "nt", "Store Python is Windows only")
    def test_taken_when_the_real_file_is_missing(self):
        self.store_copy("3.9", "OLDER", age=100)
        self.store_copy("3.12", "NEWER")
        self.assertEqual(gui.store_python_copy(self.path).count("3.12"), 1)
        self.assertEqual(gui.load_settings(self.path)["shares"][0]["name"], "NEWER")

    @unittest.skipUnless(os.name == "nt", "Store Python is Windows only")
    def test_the_real_file_wins(self):
        self.store_copy("3.9", "STORE")
        settings = gui.default_settings()
        settings["shares"] = [{"name": "REAL", "folder": self.tmp, "writable": False}]
        gui.save_settings(self.path, settings)
        self.assertEqual(gui.load_settings(self.path)["shares"][0]["name"], "REAL")

    def test_only_for_files_in_appdata(self):
        elsewhere = os.path.join(self.tmp, "elsewhere", "pcdrive.json")
        self.assertIsNone(gui.store_python_copy(elsewhere))
        self.assertEqual(gui.load_settings(elsewhere)["shares"], [])


class GuiTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest("no display: %s" % exc)
        self.root.withdraw()
        self.tmp = tempfile.mkdtemp(prefix="pcdrive_gui_")
        self.share = os.path.join(self.tmp, "share")
        os.mkdir(self.share)
        # PCLink gives a host name in lower case to the C64 as HELLO (ideservd's mapping)
        with open(os.path.join(self.share, "hello.prg"), "wb") as f:
            f.write(b"\x01\x08hello from the pc")
        self.settings_path = os.path.join(self.tmp, "settings", "pcdrive.json")
        self.errors = []
        self._showerror = gui.messagebox.showerror
        gui.messagebox.showerror = lambda title, text, **kw: self.errors.append(text)

    def tearDown(self):
        gui.messagebox.showerror = self._showerror
        if getattr(self, "app", None):
            self.app.close()
        if getattr(self, "root", None):
            self.root.destroy()
        # Free the window here, in the Tk thread: left to the cycle collector it can
        # be freed in a server thread, and Tcl aborts the process on that.
        self.app = self.root = None
        gc.collect()
        shutil.rmtree(getattr(self, "tmp", ""), ignore_errors=True)

    def settings(self, **ide64):
        s = gui.default_settings()
        s["shares"] = [{"name": "games", "folder": self.share, "writable": False}]
        s["ultimate"]["port"] = free_port()
        s["ultimate"]["discovery"] = False
        s["ide64"].update(ide64)
        s["log_level"] = 2
        gui.save_settings(self.settings_path, s)
        return s

    def pump_until(self, cond, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if cond():
                return True
            time.sleep(0.02)
        self.root.update()
        return cond()

    def test_serves_ultimate_and_ide64_together(self):
        listener = Listener()
        try:
            s = self.settings(enabled=True, network=True,
                              addresses="127.0.0.1:%d" % listener.port)
            self.app = gui.App(self.root, self.settings_path)
            self.app.start()
            self.assertEqual(self.errors, [])
            self.assertEqual(self.app.start_button.cget("text"), "Stop")

            # The Ultimate side
            with Client("127.0.0.1", s["ultimate"]["port"]) as c:
                names = [e.name for e in c.list("")]
                self.assertIn(b"hello.prg", names)
                self.assertEqual(c.get("hello.prg"), b"\x01\x08hello from the pc")
                self.assertTrue(self.pump_until(
                    lambda: "Connected" in self.app.ult_status.cget("text")))
                self.assertIn("127.0.0.1", self.app.ult_status.cget("text"))
            self.assertTrue(self.pump_until(
                lambda: "disconnected" in self.app.log_ult.content()))
            self.assertIn("connection from 127.0.0.1", self.app.log_ult.content())
            self.assertIn("LIST", self.app.log_ult.content())  # "Log every request" is on
            # What a user watches: the file, by share name, and how much went over
            self.assertIn("127.0.0.1 opened games/hello.prg", self.app.log_ult.content())
            self.assertIn("127.0.0.1 closed games/hello.prg: read 19 bytes", self.app.log_ult.content())

            # The IDE64 side, at the same time
            link = listener.accept()
            try:
                reply = link.load(0, b"HELLO")
                self.assertIn(b"hello from the pc", reply)
                self.assertTrue(self.pump_until(
                    lambda: "connected" in self.app.ide_status.cget("text")))
                self.assertTrue(self.pump_until(
                    lambda: "connected to 127.0.0.1" in self.app.log_ide.content()))
                ok = self.pump_until(lambda: "loaded games/hello.prg: 19 bytes in" in
                                     self.app.log_ide.content())
                self.assertTrue(ok, self.app.log_ide.content())
                self.assertIn("load games/hello.prg", self.app.log_ide.content())
            finally:
                link.close()

            # The All tab has both, marked
            all_log = self.app.log_all.content()
            self.assertIn("Ultimate", all_log)
            self.assertIn("IDE64", all_log)

            # Settings are locked while serving, and come back after Stop
            self.assertIn("disabled", self.app.controls[0].state())
            self.app.stop()
            self.assertEqual(self.app.start_button.cget("text"), "Start")
            self.assertNotIn("disabled", self.app.controls[0].state())
            self.assertEqual(self.app.ult_status.cget("text"), "Stopped")
            # The port is free again
            again = socket.socket()
            if os.name != "nt":
                again.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            again.bind(("0.0.0.0", s["ultimate"]["port"]))
            again.close()
        finally:
            listener.close()

    def test_stop_ends_connected_ultimates(self):
        # The firmware keeps its connection open, so Stop must end it: otherwise
        # the Ultimate would go on with the old settings (say, writing allowed).
        s = self.settings()
        self.app = gui.App(self.root, self.settings_path)
        self.app.toggle_writable(self.app.share_list.get_children()[0])
        self.app.start()
        c = Client("127.0.0.1", s["ultimate"]["port"])
        try:
            c.list("")
            self.assertTrue(self.pump_until(lambda: self.app.services.server.client_list()))
            t0 = time.monotonic()
            self.app.stop()
            self.assertLess(time.monotonic() - t0, 3.0)
            with self.assertRaises((OSError, ConnectionError, EOFError)):
                c.list("")
                c.list("")  # a reset can show only on the second request
            self.assertTrue(self.pump_until(
                lambda: "127.0.0.1:%d disconnected" % c.sock.getsockname()[1]
                in self.app.log_ult.content()))
        finally:
            try:
                c.close()
            except OSError:
                pass

    def test_port_in_use_is_reported(self):
        s = self.settings()
        blocker = socket.socket()
        blocker.bind(("0.0.0.0", s["ultimate"]["port"]))
        blocker.listen(1)
        try:
            self.app = gui.App(self.root, self.settings_path)
            self.app.start()
            self.assertEqual(len(self.errors), 1)
            self.assertIn("Can't listen on port %d" % s["ultimate"]["port"], self.errors[0])
            self.assertIsNone(self.app.services)
            self.assertEqual(self.app.start_button.cget("text"), "Start")
        finally:
            blocker.close()

    def test_bad_settings_are_refused(self):
        s = self.settings(enabled=True, network=True, addresses="")
        self.app = gui.App(self.root, self.settings_path)
        self.app.start()
        self.assertIn("address of the machine the IDE64 is in", self.errors[-1])
        self.app.ide_addresses.set("usb")
        self.app.start()
        self.assertIn("usb is not a network address", self.errors[-1])
        self.app.ide_network.set(False)
        self.app.start()
        self.assertIn("Tick how the IDE64s are reached", self.errors[-1])
        self.app.ide_enabled.set(False)
        self.app.ult_enabled.set(False)
        self.app.start()
        self.assertIn("Turn on serving", self.errors[-1])
        self.app.ult_enabled.set(True)
        self.app.ult_port.set("99999")
        self.app.start()
        self.assertIn("port must be a number", self.errors[-1])
        self.assertIsNone(self.app.services)
        del s

    def test_settings_are_kept(self):
        self.settings()
        self.app = gui.App(self.root, self.settings_path)
        self.app.ult_password.set("secret")
        self.app.ide_addresses.set("192.168.0.128")
        self.app.ide_usb_devices.set("FT1")
        self.app.ide_eth_networks.set("2")
        self.app.save()
        loaded = gui.load_settings(self.settings_path)
        self.assertEqual(loaded["ultimate"]["password"], "secret")
        self.assertEqual(loaded["ide64"]["addresses"], "192.168.0.128")
        self.assertEqual(loaded["ide64"]["usb_devices"], "FT1")
        self.assertEqual(loaded["ide64"]["eth_networks"], "2")
        self.assertEqual(loaded["shares"],
                         [{"name": "games", "folder": self.share, "writable": False}])
        # A bad port doesn't keep the rest from being saved
        self.app.ult_port.set("x")
        self.app.ide_addresses.set("192.168.0.64")
        self.app.save()
        loaded = gui.load_settings(self.settings_path)
        self.assertEqual(loaded["ide64"]["addresses"], "192.168.0.64")
        self.assertEqual(loaded["ultimate"]["port"], self.app.settings["ultimate"]["port"])

    def test_writable_per_share(self):
        work = os.path.join(self.tmp, "work")
        os.mkdir(work)
        s = self.settings()
        s["shares"].append({"name": "work", "folder": work, "writable": False})
        gui.save_settings(self.settings_path, s)
        self.app = gui.App(self.root, self.settings_path)
        games, work_item = self.app.share_list.get_children()
        self.app.toggle_writable(work_item)  # saved at once
        self.assertEqual([e["writable"] for e in gui.load_settings(self.settings_path)["shares"]],
                         [False, True])
        self.assertEqual(self.app.share_list.item(work_item, "values")[1], gui.WRITABLE_MARK)
        self.app.toggle_writable(games)
        self.app.toggle_writable(games)
        self.assertEqual(self.app.share_list.item(games, "values")[1], gui.READ_ONLY_MARK)
        # The button says what it will do to the selected share
        button = self.app.writable_button
        self.assertEqual(self.app.share_list.selection(), (games,))  # the first, from the start
        self.assertTrue(button.instate(["!disabled"]))
        self.app.share_list.selection_set(work_item)
        self.root.update()
        self.assertEqual(str(button.cget("text")), "Make read-only")
        self.app.share_list.selection_set(games)
        self.root.update()
        self.assertEqual(str(button.cget("text")), "Allow writing")
        self.app.start()
        self.assertEqual(self.errors, [])
        try:
            self.assertTrue(self.pump_until(
                lambda: "(read-only)" in self.app.log_ult.content()))
            self.assertIn("share games", self.app.log_ult.content())
            self.assertIn("(writable)", self.app.log_ult.content())
            with Client("127.0.0.1", s["ultimate"]["port"]) as c:
                c.put("work/new.prg", b"new")
                with self.assertRaises(gui.srv.PCDriveError) as cm:
                    c.put("games/new.prg", b"new")
                self.assertEqual(cm.exception.status, gui.srv.ST_READ_ONLY)
            self.assertTrue(os.path.exists(os.path.join(work, "new.prg")))
            self.assertFalse(os.path.exists(os.path.join(self.share, "new.prg")))
            # While serving too: it starts again with the new setting
            self.app.writable_button.invoke()
            self.assertEqual(self.errors, [])
            self.assertEqual(self.app.share_list.item(games, "values")[1], gui.WRITABLE_MARK)
            self.assertEqual(str(button.cget("text")), "Make read-only")
            with Client("127.0.0.1", s["ultimate"]["port"]) as c:
                c.put("games/new.prg", b"new")
            self.assertTrue(os.path.exists(os.path.join(self.share, "new.prg")))
            self.app.toggle_writable(games)
            with Client("127.0.0.1", s["ultimate"]["port"]) as c:
                with self.assertRaises(gui.srv.PCDriveError) as cm:
                    c.put("games/other.prg", b"new")
                self.assertEqual(cm.exception.status, gui.srv.ST_READ_ONLY)
        finally:
            self.app.stop()
        # Rename keeps the mark
        self.app.share_list.selection_set(work_item)
        ask = gui.simpledialog.askstring
        gui.simpledialog.askstring = lambda *a, **kw: "work2"
        try:
            self.app.rename_share()
        finally:
            gui.simpledialog.askstring = ask
        self.assertEqual(gui.load_settings(self.settings_path)["shares"][1],
                         {"name": "work2", "folder": work, "writable": True})

    def test_old_allow_writing_is_kept_per_share(self):
        os.makedirs(os.path.dirname(self.settings_path), exist_ok=True)
        for old, expect in ((True, True), (False, False)):
            with open(self.settings_path, "w", encoding="utf-8") as f:
                gui.json.dump({"writable": old, "shares": [
                    {"name": "games", "folder": self.share},
                    {"name": "x", "folder": "/nowhere", "writable": not expect}]}, f)
            loaded = gui.load_settings(self.settings_path)
            self.assertNotIn("writable", loaded)
            self.assertEqual([e["writable"] for e in loaded["shares"]], [expect, not expect])

    def open_options(self):
        self.app.open_options()
        self.root.update()
        return self.app.options_window

    def test_options_are_saved_and_reach_the_servers(self):
        listener = Listener()
        try:
            self.settings(enabled=True, network=True, addresses="127.0.0.1:%d" % listener.port)
            self.app = gui.App(self.root, self.settings_path)
            win = self.open_options()
            self.assertIs(self.open_options(), win)  # one window only
            self.app.opt_bind.set("127.0.0.1")
            win.bind_box.event_generate("<<ComboboxSelected>>")
            win.follow_box.invoke()
            win.name_buttons["whole"].invoke()
            win.level_buttons[0].invoke()
            self.app.opt_lines.set("700")
            self.app.lines_changed()
            o = gui.load_settings(self.settings_path)["options"]
            self.assertEqual(o, {"bind": "127.0.0.1", "follow_links": True, "names": "whole",
                                 "log_lines": 700})
            self.assertEqual(gui.load_settings(self.settings_path)["log_level"], 0)
            self.assertEqual(self.app.log_all.max_lines, 700)

            self.app.start()
            self.assertEqual(self.errors, [])
            config = self.app.services.server.config
            self.assertEqual((config.bind, config.follow_links), ("127.0.0.1", True))
            self.assertEqual(self.app.services.server.server_address[0], "127.0.0.1")
            link = self.app.services.links[0].server
            self.assertEqual((link.nameconversion, link.follow_links),
                             (gui.pclink.NC_IGNOREDOT, True))
            # Locked while serving, except the log ones
            for w in (win.bind_box, win.follow_box, win.name_buttons["dot"]):
                self.assertIn("disabled", w.state())
            for w in (win.level_buttons[2], win.lines_box):
                self.assertNotIn("disabled", w.state())
            win.level_buttons[2].invoke()  # live: the bar's tickbox is the same setting
            self.assertTrue(self.app.services.server.verbose == 2 and link.verbose)
            self.app.stop()
            self.assertNotIn("disabled", win.bind_box.state())
            win.close()
            self.assertIsNone(self.app.options_window)
        finally:
            listener.close()

    def test_bad_listen_address_is_refused(self):
        s = self.settings()
        s["options"]["bind"] = "192.168.0"
        gui.save_settings(self.settings_path, s)
        self.app = gui.App(self.root, self.settings_path)
        self.app.start()
        self.assertIn("The listen address 192.168.0 is not", self.errors[-1])
        self.assertIsNone(self.app.services)
        self.assertEqual(gui.bind_address(gui.ALL_CARDS), "0.0.0.0")
        self.assertEqual(gui.bind_address(""), "0.0.0.0")
        # An address this PC hasn't: the error names it
        self.app.opt_bind.set("192.0.2.77")
        self.app.start()
        self.assertIn("Can't listen on address 192.0.2.77, port", self.errors[-1])

    def test_errors_only_and_lines_kept(self):
        self.settings()
        self.app = gui.App(self.root, self.settings_path)
        self.app.log_level.set(0)
        self.app.log("ultimate", 1, "opened games/x.prg")
        self.app.log("ultimate", 1, "couldn't open games/y.prg")
        self.app.log("", 1, "the window's own message")
        self.app.pump(reschedule=False)
        text = self.app.log_ult.content()
        self.assertNotIn("x.prg", text)
        self.assertIn("y.prg", text)
        self.assertIn("own message", text)
        self.app.log_level.set(1)
        self.app.opt_lines.set("150")
        self.app.lines_changed()
        for i in range(400):
            self.app.log("ultimate", 1, "line %d" % i)
        self.app.pump(reschedule=False)
        lines = self.app.log_ult.content().splitlines()
        self.assertEqual(len(lines), 150)
        self.assertTrue(lines[-1].endswith("line 399"))
        self.app.opt_lines.set("nonsense")
        self.app.lines_changed()
        self.assertEqual(self.app.opt_lines.get(), "150")
        self.assertEqual(gui.log_lines_of("5"), 100)

    def test_old_detail_switch_is_the_log_level(self):
        os.makedirs(os.path.dirname(self.settings_path), exist_ok=True)
        for old, level in ((True, 2), (False, 1)):
            with open(self.settings_path, "w", encoding="utf-8") as f:
                gui.json.dump({"detail": old}, f)
            loaded = gui.load_settings(self.settings_path)
            self.assertEqual(loaded["log_level"], level)
            self.assertNotIn("detail", loaded)
        with open(self.settings_path, "w", encoding="utf-8") as f:
            gui.json.dump({"log_level": 7, "options": {"names": "x", "log_lines": "y"}}, f)
        loaded = gui.load_settings(self.settings_path)
        self.assertEqual((loaded["log_level"], loaded["options"]["names"],
                          loaded["options"]["log_lines"]), (1, "dot", gui.MAX_LOG_LINES))

    def test_tickboxes_are_saved_when_clicked(self):
        self.settings(enabled=True, network=True, usb=False, eth=False, images=False)
        self.app = gui.App(self.root, self.settings_path)
        boxes = self.app.ide_link_boxes
        fields = self.app.ide_link_fields
        # A field is greyed out while its tickbox is off
        self.assertNotIn("disabled", fields["network"].state())
        self.assertIn("disabled", fields["usb"].state())
        self.assertIn("disabled", fields["eth"].state())
        for key in ("usb", "eth"):
            boxes[key].invoke()
        boxes["network"].invoke()
        self.assertIn("disabled", self.app.ide_image_writes_box.state())  # images off
        self.app.ide_images_box.invoke()
        self.assertNotIn("disabled", self.app.ide_image_writes_box.state())
        self.app.ide_image_writes_box.invoke()
        loaded = gui.load_settings(self.settings_path)  # no save() call: the clicks saved
        self.assertEqual([loaded["ide64"][k] for k in ("network", "usb", "eth", "images",
                                                        "image_writes")],
                         [False, True, True, True, True])
        self.assertIn("disabled", fields["network"].state())
        self.assertNotIn("disabled", fields["usb"].state())
        # "Serve IDE64s" off greys out the whole panel, and is saved too
        self.app.ide_enabled.set(True)
        self.app.option_changed()
        self.app.ide_enabled.set(False)
        self.app.option_changed()
        self.assertFalse(gui.load_settings(self.settings_path)["ide64"]["enabled"])
        for w in list(boxes.values()) + list(fields.values()) + [self.app.ide_images_box]:
            self.assertIn("disabled", w.state())
        # Each opens again with what was saved
        self.app.close()
        self.root.destroy()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = gui.App(self.root, self.settings_path)
        self.assertEqual([v.get() for v in (self.app.ide_network, self.app.ide_usb,
                                            self.app.ide_eth, self.app.ide_images,
                                            self.app.ide_image_writes)],
                         [False, True, True, True, True])
        # ...and greys out the same fields
        self.app.ide_enabled.set(True)
        self.app.option_changed()
        self.assertNotIn("disabled", self.app.ide_link_fields["usb"].state())
        self.assertIn("disabled", self.app.ide_link_fields["network"].state())

    def test_old_settings_file_is_split_into_links(self):
        os = gui.os
        os.makedirs(os.path.dirname(self.settings_path), exist_ok=True)
        with open(self.settings_path, "w", encoding="utf-8") as f:
            gui.json.dump({"ide64": {"enabled": True,
                                     "targets": "192.168.0.64, usb:FT1, eth:2, host:1234"}}, f)
        ide = gui.load_settings(self.settings_path)["ide64"]
        self.assertNotIn("targets", ide)
        self.assertEqual((ide["network"], ide["addresses"]), (True, "192.168.0.64, host:1234"))
        self.assertEqual((ide["usb"], ide["usb_devices"]), (True, "FT1"))
        self.assertEqual((ide["eth"], ide["eth_networks"]), (True, "2"))
        self.assertEqual(gui.ide64_targets(ide),
                         ["192.168.0.64", "host:1234", "usb:FT1", "eth:2"])
        with open(self.settings_path, "w", encoding="utf-8") as f:
            gui.json.dump({"ide64": {"enabled": True, "targets": "usb, eth@10.0.0.2"}}, f)
        ide = gui.load_settings(self.settings_path)["ide64"]
        self.assertEqual([ide[k] for k in ("network", "usb", "usb_devices", "eth",
                                           "eth_networks")],
                         [False, True, "", True, "0@10.0.0.2"])
        self.assertEqual(gui.ide64_targets(ide), ["usb", "eth:0@10.0.0.2"])

    def test_ide64_targets(self):
        def targets(**kw):
            ide = dict(gui.default_settings()["ide64"], network=False)
            ide.update(kw)
            return gui.ide64_targets(ide)
        self.assertEqual(targets(network=True, addresses="a, b:1234; [::1]:99"),
                         ["a", "b:1234", "[::1]:99"])
        self.assertEqual(targets(usb=True), ["usb"])
        self.assertEqual(targets(usb=True, usb_devices="FT1, usb:FT2"), ["usb:FT1", "usb:FT2"])
        self.assertEqual(targets(eth=True), ["eth:0"])
        self.assertEqual(targets(eth=True, eth_networks=""), ["eth"])
        self.assertEqual(targets(eth=True, eth_networks="1, 2@10.0.0.2, @10.0.0.3"),
                         ["eth:1", "eth:2@10.0.0.2", "eth@10.0.0.3"])
        self.assertEqual(targets(network=True, addresses="ethan-pc"), ["ethan-pc"])
        for bad in ({}, {"network": True}, {"network": True, "addresses": "eth:1"},
                    {"eth": True, "eth_networks": "300"}, {"eth": True, "eth_networks": "1, 1"},
                    {"network": True, "addresses": "a, a:64245"}):
            with self.assertRaises(ValueError, msg=bad):
                targets(**bad)

    def test_parse_targets(self):
        self.assertEqual(gui.parse_targets("a, b:1234; [::1]:99, usb"),
                         ["a", "b:1234", "[::1]:99", "usb"])
        for bad in ("host:0", "a, a:64245", "usb, usb", "usb, usb:FT1"):
            with self.assertRaises(ValueError, msg=bad):
                gui.parse_targets(bad)
        self.assertEqual(gui.parse_targets("usb:FT1, usb:FT2"), ["usb:FT1", "usb:FT2"])

    def test_usb_link_waits_for_its_device(self):
        # No IDE64 USB device here: the link says so once, shows "waiting", stops at once
        self.settings(enabled=True, network=False, usb=True, usb_devices="no-such-serial")
        self.app = gui.App(self.root, self.settings_path)
        self.app.ult_enabled.set(False)
        self.app.start()
        self.assertEqual(self.errors, [])
        self.assertTrue(self.pump_until(
            lambda: "waiting for the device" in self.app.ide_status.cget("text"), 5))
        self.assertIn("USB no-such-serial", self.app.ide_status.cget("text"))
        self.assertTrue(self.pump_until(lambda: "USB no-such-serial:" in self.app.log_ide.content()))
        t0 = time.monotonic()
        self.app.stop()
        self.assertLess(time.monotonic() - t0, 2.0)


if __name__ == "__main__":
    unittest.main()
