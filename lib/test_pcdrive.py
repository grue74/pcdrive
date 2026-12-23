#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Host tests for the PC Drive server (tools/pcdrive/lib/pcdrive_server.py).

    python3 tools/pcdrive/lib/test_pcdrive.py -v

Each test starts a server on 127.0.0.1 over a fresh temporary folder and talks
to it with pcdrive_client.Client, the same requests the firmware sends.
"""

import argparse
import contextlib
import io
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pcdrive_server as srv  # noqa: E402
from pcdrive_client import Client  # noqa: E402
from pcdrive_server import PCDriveError  # noqa: E402


def make_config(shares, writable=False, password=""):
    return argparse.Namespace(
        shares=srv.parse_shares(shares), writable=writable, port=0, bind="127.0.0.1",
        password=password, name="testhost", follow_links=False, no_discovery=True,
        verbose=0, quiet=True)


class PortInUse(unittest.TestCase):
    """A second server on a port in use fails, on Windows too (no SO_REUSEADDR)."""

    def test_second_server_fails(self):
        first = srv.Server(make_config([tempfile.gettempdir()]))
        try:
            config = make_config([tempfile.gettempdir()])
            config.port = first.server_address[1]
            with self.assertRaises(OSError):
                srv.Server(config).server_close()
        finally:
            first.server_close()

    def test_restart_on_the_same_port(self):
        first = srv.Server(make_config([tempfile.gettempdir()]))
        thread = threading.Thread(target=first.serve_forever, daemon=True)
        thread.start()
        port = first.server_address[1]
        with socket.create_connection(("127.0.0.1", port)) as sock:
            first.shutdown()
            first.server_close()
            sock.close()
        config = make_config([tempfile.gettempdir()])
        config.port = port
        srv.Server(config).server_close()


class ServerCase(unittest.TestCase):
    writable = False
    password = ""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pcdrive_")
        self.share = os.path.join(self.tmp, "share")
        os.mkdir(self.share)
        self.populate()
        self.start([self.share])

    def populate(self):
        os.mkdir(os.path.join(self.share, "Games"))
        with open(os.path.join(self.share, "Games", "Hello.prg"), "wb") as f:
            f.write(b"\x01\x08" + bytes(range(256)) * 4)
        with open(os.path.join(self.share, "big.bin"), "wb") as f:
            f.write(os.urandom(200000))
        with open(os.path.join(self.tmp, "secret.txt"), "wb") as f:
            f.write(b"outside the share")

    def start(self, shares):
        self.server = srv.Server(make_config(shares, self.writable, self.password))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def client(self, **kw):
        kw.setdefault("password", self.password)
        return Client("127.0.0.1", self.port, **kw)

    def assertStatus(self, status, func, *args):
        with self.assertRaises(PCDriveError) as cm:
            func(*args)
        self.assertEqual(cm.exception.status, status, cm.exception.message)


class ReadOnlyTests(ServerCase):
    def test_hello(self):
        with self.client() as c:
            self.assertEqual(c.version, 1)
            self.assertEqual(c.max_io, 65536)
            self.assertEqual(c.caps & srv.CAP_WRITABLE, 0)
            self.assertEqual(c.server_name, "testhost")
            self.assertEqual(c.ping(b"abc"), b"abc")

    def test_hello_required(self):
        sock = socket.create_connection(("127.0.0.1", self.port))
        sock.sendall(srv.HEADER.pack(0, srv.OP_LIST, 0, 7))
        length, op, status, tag = srv.HEADER.unpack(sock.recv(8))
        self.assertEqual((op, status, tag), (srv.OP_LIST, srv.ST_PROTOCOL, 7))
        sock.recv(length)
        self.assertEqual(sock.recv(1), b"")  # server closed the connection
        sock.close()

    def test_list_and_stat(self):
        with self.client() as c:
            names = [(e.name, e.is_dir) for e in c.list("")]
            self.assertEqual(names, [(b"big.bin", False), (b"Games", True)])
            e = c.stat("Games/Hello.prg")
            self.assertEqual((e.name, e.size, e.is_dir), (b"Hello.prg", 1026, False))
            self.assertTrue(e.attr & srv.A_READ_ONLY)

    def test_case_insensitive_lookup(self):
        with self.client() as c:
            e = c.stat("GAMES/HELLO.PRG")
            self.assertEqual(e.size, 1026)
            self.assertEqual(c.get("games/hello.prg")[:2], b"\x01\x08")

    def test_not_found(self):
        with self.client() as c:
            self.assertStatus(srv.ST_NOT_FOUND, c.stat, "nope.prg")
            self.assertStatus(srv.ST_NO_PATH, c.stat, "nope/x.prg")
            self.assertStatus(srv.ST_NO_PATH, c.stat, "big.bin/x.prg")

    def test_read_offsets(self):
        with open(os.path.join(self.share, "big.bin"), "rb") as f:
            data = f.read()
        with self.client() as c:
            h, e = c.open("big.bin")
            self.assertEqual(e.size, len(data))
            self.assertEqual(c.read(h, 0, 512), data[:512])
            self.assertEqual(c.read(h, 123457, 1000), data[123457:124457])
            self.assertEqual(c.read(h, len(data) - 10, 100), data[-10:])
            self.assertEqual(c.read(h, len(data) + 10, 100), b"")
            self.assertStatus(srv.ST_INVALID, c.read, h, 0, 65537)
            c.close_handle(h)
            self.assertStatus(srv.ST_BAD_HANDLE, c.read, h, 0, 1)
            self.assertEqual(c.get("big.bin"), data)
            self.assertEqual(c.get("big.bin", 512), data)

    def test_read_only_refuses_writes(self):
        with self.client() as c:
            self.assertStatus(srv.ST_READ_ONLY, c.open, "new.prg", srv.M_WRITE | srv.M_CREATE)
            self.assertStatus(srv.ST_READ_ONLY, c.open, "big.bin", srv.M_READ | srv.M_WRITE)
            self.assertStatus(srv.ST_READ_ONLY, c.mkdir, "x")
            self.assertStatus(srv.ST_READ_ONLY, c.delete, "big.bin")
            self.assertStatus(srv.ST_READ_ONLY, c.rename, "big.bin", "b.bin")
            self.assertStatus(srv.ST_READ_ONLY, c.setattr, "big.bin", srv.A_READ_ONLY, srv.A_READ_ONLY)
        self.assertTrue(os.path.exists(os.path.join(self.share, "big.bin")))

    def test_path_escapes(self):
        with self.client() as c:
            for bad in ("..", "../secret.txt", "Games/../../secret.txt", "./big.bin",
                        "Games/./Hello.prg"):
                with self.assertRaises(PCDriveError, msg=bad) as cm:
                    c.stat(bad)
                self.assertIn(cm.exception.status, (srv.ST_INVALID, srv.ST_NOT_FOUND,
                                                     srv.ST_NO_PATH), bad)
            # Absolute paths and drive letters are just names that don't exist
            secret = os.path.join(self.tmp, "secret.txt")
            for bad in (secret, secret.replace("\\", "/"), "C:/Windows/win.ini",
                        "C:\\Windows\\win.ini", "/etc/passwd", "\\..\\secret.txt"):
                with self.assertRaises(PCDriveError, msg=bad):
                    c.get(bad)

    @unittest.skipIf(not hasattr(os, "symlink"), "no symlinks")
    def test_symlink_out_of_share(self):
        link = os.path.join(self.share, "escape")
        try:
            os.symlink(self.tmp, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create symlinks here")
        with self.client() as c:
            self.assertNotIn(b"escape", [e.name for e in c.list("")])
            self.assertStatus(srv.ST_NOT_FOUND, c.stat, "escape")
            self.assertStatus(srv.ST_NO_PATH, c.get, "escape/secret.txt")

    def test_wrong_password_with_none_set(self):
        self.assertRaises(PCDriveError, Client, "127.0.0.1", self.port, password="x")

    def test_list_continuation(self):
        many = os.path.join(self.share, "many")
        os.mkdir(many)
        for i in range(3000):
            open(os.path.join(many, "file-with-a-long-name-%04d.prg" % i), "wb").close()
        with self.client() as c:
            entries = c.list("many")
        self.assertEqual(len(entries), 3000)
        self.assertEqual(len({e.name for e in entries}), 3000)

    def test_frame_too_long_closes(self):
        with self.client() as c:
            c.sock.sendall(srv.HEADER.pack(srv.MAX_PAYLOAD + 1, srv.OP_PING, 0, 1))
            self.assertEqual(c.sock.recv(1), b"")


class NameMappingTests(ServerCase):
    def populate(self):
        for name in ("Pärsik.prg", "日本.d64", "plain.prg"):
            with open(os.path.join(self.share, name), "wb") as f:
                f.write(name.encode("utf-8"))

    def test_cp437_names(self):
        with self.client() as c:
            names = sorted(e.name for e in c.list(""))
            self.assertIn("Pärsik.prg".encode("cp437"), names)
            self.assertIn(b"__.d64", names)  # characters cp437 lacks become _
            self.assertEqual(c.get("__.d64"), "日本.d64".encode("utf-8"))
            self.assertEqual(c.get("Pärsik.prg".encode("cp437")), "Pärsik.prg".encode("utf-8"))

    def test_long_names_cut(self):
        long_name = "x" * 200 + ".prg"
        open(os.path.join(self.share, long_name), "wb").close()
        with self.client(max_name=40) as c:
            names = [e.name for e in c.list("")]
            self.assertIn(b"x" * 40, names)
            self.assertEqual(c.stat(b"x" * 40).size, 0)

    def test_utf8_client(self):
        with self.client(charset="utf-8") as c:
            self.assertEqual(c.get("日本.d64".encode("utf-8")), "日本.d64".encode("utf-8"))


class WritableTests(ServerCase):
    writable = True
    password = "sekret"

    def test_wrong_password(self):
        with self.assertRaises(PCDriveError) as cm:
            Client("127.0.0.1", self.port, password="wrong")
        self.assertEqual(cm.exception.status, srv.ST_AUTH)

    def test_put_get_roundtrip(self):
        data = os.urandom(150000)
        with self.client() as c:
            self.assertTrue(c.caps & srv.CAP_WRITABLE)
            c.put("Games/new.d64", data)
            self.assertEqual(c.get("Games/new.d64"), data)
        with open(os.path.join(self.share, "Games", "new.d64"), "rb") as f:
            self.assertEqual(f.read(), data)

    def test_write_in_place(self):
        with self.client() as c:
            h, e = c.open("big.bin", srv.M_READ | srv.M_WRITE)
            c.write(h, 1000, b"ABCD")
            self.assertEqual(c.read(h, 998, 8)[2:6], b"ABCD")
            c.truncate(h, 5000)
            c.close_handle(h)
            self.assertEqual(c.stat("big.bin").size, 5000)

    def test_create_modes(self):
        with self.client() as c:
            h, _ = c.open("x.prg", srv.M_WRITE | srv.M_CREATE | srv.M_EXCLUSIVE)
            c.write(h, 0, b"one")
            c.close_handle(h)
            self.assertStatus(srv.ST_EXISTS, c.open, "x.prg",
                              srv.M_WRITE | srv.M_CREATE | srv.M_EXCLUSIVE)
            self.assertStatus(srv.ST_EXISTS, c.open, "X.PRG",
                              srv.M_WRITE | srv.M_CREATE | srv.M_EXCLUSIVE)
            h, _ = c.open("X.PRG", srv.M_WRITE | srv.M_CREATE | srv.M_TRUNCATE)  # same file
            c.close_handle(h)
            self.assertEqual(c.stat("x.prg").size, 0)
            self.assertStatus(srv.ST_NOT_FOUND, c.open, "y.prg", srv.M_WRITE)
            self.assertStatus(srv.ST_NO_PATH, c.open, "nodir/y.prg", srv.M_WRITE | srv.M_CREATE)
            self.assertStatus(srv.ST_IS_DIR, c.open, "Games", srv.M_READ)
        self.assertEqual(sorted(n.lower() for n in os.listdir(self.share)).count("x.prg"), 1)

    def test_bad_new_names(self):
        with self.client() as c:
            for bad in ("a:b.prg", "Games/..", "Games/.", "back\\slash"):
                with self.assertRaises(PCDriveError, msg=bad):
                    c.open(bad, srv.M_WRITE | srv.M_CREATE)
            if srv.WINDOWS:
                for bad in ("CON", "nul.prg", "com1.txt", "dot.", "space "):
                    self.assertStatus(srv.ST_INVALID, c.open, bad, srv.M_WRITE | srv.M_CREATE)
                    self.assertStatus(srv.ST_INVALID, c.mkdir, bad)

    def test_read_only_attribute(self):
        with self.client() as c:
            c.put("locked.prg", b"x")
            c.setattr("locked.prg", srv.A_READ_ONLY, srv.A_READ_ONLY)
            self.assertTrue(c.stat("locked.prg").attr & srv.A_READ_ONLY)
            self.assertTrue([e for e in c.list("") if e.name == b"locked.prg"][0].attr & srv.A_READ_ONLY)
            with self.assertRaises(PCDriveError):
                c.open("locked.prg", srv.M_READ | srv.M_WRITE)
            c.setattr("LOCKED.PRG", 0, srv.A_READ_ONLY)
            self.assertFalse(c.stat("locked.prg").attr & srv.A_READ_ONLY)
            h, _ = c.open("locked.prg", srv.M_READ | srv.M_WRITE)
            c.close_handle(h)
            self.assertStatus(srv.ST_INVALID, c.setattr, "locked.prg", 0, 0x80)
            self.assertStatus(srv.ST_DENIED, c.setattr, "", srv.A_READ_ONLY, srv.A_READ_ONLY)
            self.assertStatus(srv.ST_NOT_FOUND, c.setattr, "nope", 0, srv.A_READ_ONLY)

    def test_fat_attribute_rules(self):
        with self.client() as c:
            c.put("keep.prg", b"x")
            c.mkdir("lockdir")
            c.setattr("keep.prg", srv.A_READ_ONLY, srv.A_READ_ONLY)
            c.setattr("lockdir", srv.A_READ_ONLY, srv.A_READ_ONLY)
            self.assertTrue(c.stat("lockdir").attr & srv.A_READ_ONLY)
            # Locked entries stay, as on FAT; a locked folder still takes new files
            self.assertStatus(srv.ST_DENIED, c.delete, "keep.prg")
            self.assertStatus(srv.ST_DENIED, c.delete, "lockdir")
            c.put("lockdir/inside.prg", b"y")
            c.delete("lockdir/inside.prg")
            # A rename keeps the flags
            c.rename("lockdir", "lockdir2")
            self.assertTrue(c.stat("lockdir2").attr & srv.A_READ_ONLY)
            c.setattr("lockdir2", 0, srv.A_READ_ONLY)
            c.delete("lockdir2")
            c.setattr("keep.prg", 0, srv.A_READ_ONLY)
            # Hidden is a flag of its own
            c.setattr("keep.prg", srv.A_HIDDEN, srv.A_HIDDEN)
            listed = [e for e in c.list("") if e.name == b"keep.prg"][0]
            self.assertTrue(listed.attr & srv.A_HIDDEN)
            self.assertFalse(listed.attr & srv.A_READ_ONLY)
            c.setattr("keep.prg", 0, srv.A_HIDDEN)
            self.assertFalse(c.stat("keep.prg").attr & srv.A_HIDDEN)
            c.delete("keep.prg")
            # The attribute store is never seen, opened or made by a client
            names = [e.name for e in c.list("")]
            self.assertNotIn(srv.SIDECAR.encode(), names)
            self.assertStatus(srv.ST_NOT_FOUND, c.stat, srv.SIDECAR)
            self.assertStatus(srv.ST_INVALID, c.open, srv.SIDECAR, srv.M_WRITE | srv.M_CREATE)

    def test_mkdir_rename_delete(self):
        with self.client() as c:
            c.mkdir("New")
            self.assertStatus(srv.ST_EXISTS, c.mkdir, "new")
            c.put("New/a.prg", b"x")
            self.assertStatus(srv.ST_NOT_EMPTY, c.delete, "New")
            c.rename("New/a.prg", "New/b.prg")
            self.assertStatus(srv.ST_EXISTS, c.rename, "big.bin", "New/b.prg")
            c.rename("New/b.prg", "Games/b.prg")
            c.rename("Games/b.prg", "Games/B.PRG")  # case change only
            self.assertIn(b"B.PRG", [e.name for e in c.list("Games")])
            c.delete("Games/B.PRG")
            c.delete("New")
            self.assertStatus(srv.ST_DENIED, c.delete, "")
            self.assertStatus(srv.ST_NOT_FOUND, c.delete, "New")
            total, free = c.fsinfo()
            self.assertGreater(total, 0)


class ShareListTests(ServerCase):
    writable = True

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pcdrive_")
        self.a = os.path.join(self.tmp, "a")
        self.b = os.path.join(self.tmp, "b")
        os.mkdir(self.a)
        os.mkdir(self.b)
        with open(os.path.join(self.b, "in_b.prg"), "wb") as f:
            f.write(b"b")
        self.start(["Alpha=" + self.a, "Beta=" + self.b])

    def test_shares_as_folders(self):
        with self.client() as c:
            self.assertTrue(c.caps & srv.CAP_SHARE_LIST)
            self.assertEqual([e.name for e in c.list("")], [b"Alpha", b"Beta"])
            self.assertEqual(c.get("beta/in_b.prg"), b"b")
            self.assertStatus(srv.ST_DENIED, c.mkdir, "Gamma")
            self.assertStatus(srv.ST_DENIED, c.delete, "Beta")
            self.assertStatus(srv.ST_DENIED, c.rename, "Beta/in_b.prg", "Alpha/in_b.prg")
            c.put("Alpha/new.prg", b"n")
        self.assertTrue(os.path.exists(os.path.join(self.a, "new.prg")))


class DiscoveryTests(unittest.TestCase):
    def ask(self, bind):
        """Starts the responder with bind, asks it from 127.0.0.1; its answer or None."""
        port = free_udp_port()
        stop = threading.Event()
        config = argparse.Namespace(bind=bind, port=port, name="testhost")
        t = threading.Thread(target=srv.discovery_responder,
                             args=(config, lambda level, text: None, stop), daemon=True)
        t.start()
        try:
            c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            c.settimeout(0.5)
            try:
                for _ in range(4):  # the responder may not be listening yet
                    c.sendto(b"PCDRIVE?", ("127.0.0.1", port))
                    try:
                        return c.recvfrom(256)[0]
                    except socket.timeout:
                        continue
                return None
            finally:
                c.close()
        finally:
            stop.set()
            t.join(2)

    def test_answers_on_all_addresses(self):
        self.assertTrue(self.ask("0.0.0.0").startswith(b"PCDRIVE1 "))

    def test_bind_answers_only_through_its_address(self):
        # 127.0.0.1 reaches the PC through 127.0.0.1; the socket itself still
        # listens on all addresses, or Linux and macOS would drop broadcasts
        self.assertTrue(self.ask("127.0.0.1").startswith(b"PCDRIVE1 "))
        self.assertIsNone(self.ask("192.0.2.77"))
        self.assertEqual(srv.local_address_to("127.0.0.1"), "127.0.0.1")


def free_udp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class PerShareWritingTests(ServerCase):
    """Beta writable, Alpha read-only (the window's Writable column, --write NAME)."""
    writable = False

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pcdrive_")
        self.a = os.path.join(self.tmp, "a")
        self.b = os.path.join(self.tmp, "b")
        os.mkdir(self.a)
        os.mkdir(self.b)
        for folder in (self.a, self.b):
            os.mkdir(os.path.join(folder, "sub"))
            with open(os.path.join(folder, "file.prg"), "wb") as f:
                f.write(b"data")
        config = make_config(["Alpha=" + self.a, "Beta=" + self.b])
        config.shares[1].writable = True
        self.server = srv.Server(config)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def test_only_the_writable_share_takes_writes(self):
        with self.client() as c:
            # The Ultimate is told writing works; the read-only share flags its entries
            self.assertTrue(c.caps & srv.CAP_WRITABLE)
            flags = {e.name: e.attr & srv.A_READ_ONLY for e in c.list("")}
            self.assertEqual(flags, {b"Alpha": srv.A_READ_ONLY, b"Beta": 0})
            self.assertTrue(c.stat("Alpha").attr & srv.A_READ_ONLY)
            self.assertFalse(c.stat("Beta").attr & srv.A_READ_ONLY)
            for e in c.list("Alpha"):
                self.assertTrue(e.attr & srv.A_READ_ONLY, e.name)
            for e in c.list("Beta"):
                self.assertFalse(e.attr & srv.A_READ_ONLY, e.name)
            self.assertTrue(c.stat("Alpha/sub").attr & srv.A_READ_ONLY)

            for share in ("Alpha", "Beta"):
                ok = share == "Beta"
                calls = (
                    (c.open, share + "/new.prg", srv.M_WRITE | srv.M_CREATE),
                    (c.open, share + "/file.prg", srv.M_READ | srv.M_WRITE),
                    (c.mkdir, share + "/sub/x"),
                    (c.setattr, share + "/file.prg", srv.A_HIDDEN, srv.A_HIDDEN),
                    (c.rename, share + "/file.prg", share + "/moved.prg"),
                    (c.delete, share + "/sub/x" if ok else share + "/sub"),
                )
                for func, *args in calls:
                    if ok:
                        result = func(*args)
                        if func == c.open:
                            c.close_handle(result[0])
                    else:
                        self.assertStatus(srv.ST_READ_ONLY, func, *args)
            # Reading the read-only share still works, and a read handle can't write
            self.assertEqual(c.get("Alpha/file.prg"), b"data")
            h, _ = c.open("Alpha/file.prg", srv.M_READ)
            self.assertStatus(srv.ST_READ_ONLY, c.write, h, 0, b"x")
            self.assertStatus(srv.ST_READ_ONLY, c.truncate, h, 0)
            c.close_handle(h)
            # A handle in the writable share writes
            h, _ = c.open("Beta/new.prg", srv.M_READ | srv.M_WRITE)
            self.assertEqual(c.write(h, 0, b"new"), 3)
            c.close_handle(h)
        self.assertEqual(sorted(os.listdir(self.a)), ["file.prg", "sub"])
        self.assertEqual(os.listdir(os.path.join(self.a, "sub")), [])
        with open(os.path.join(self.a, "file.prg"), "rb") as f:
            self.assertEqual(f.read(), b"data")
        self.assertIn("moved.prg", os.listdir(self.b))
        with open(os.path.join(self.b, "new.prg"), "rb") as f:
            self.assertEqual(f.read(), b"new")

    def test_nothing_writable_is_still_read_only(self):
        self.server.config.shares[1].writable = False
        with self.client() as c:
            self.assertFalse(c.caps & srv.CAP_WRITABLE)
            self.assertStatus(srv.ST_READ_ONLY, c.mkdir, "Beta/x")

    def test_write_option(self):
        # --write NAME on the command line: parse only, by running main() up to the
        # listener with a bad port so it stops there
        out = io.StringIO()
        with contextlib.redirect_stderr(out), self.assertRaises(SystemExit):
            srv.main(["--write", "Gamma", "Alpha=" + self.a, "Beta=" + self.b])
        self.assertIn("--write Gamma: no share has that name (shares: Alpha, Beta)",
                      out.getvalue())


if __name__ == "__main__":
    unittest.main()
