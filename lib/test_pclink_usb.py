#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for pclink_usb.py, PCLink over the IDE64 USB device.

No IDE64 USB device is needed:

- The whole scripted session of test_pclink.py runs through UsbDriver with a
  fake back end that carries the FIFO bytes over a socket to the scripted C64,
  and must give the same replies as the TCP driver.
- Pulling the cable (the fake reports the device gone) ends the session, and
  the link serves the next one.
- The event character is set where ideservd sets it.
- On Linux and macOS a pseudo terminal stands in for /dev/ttyUSBn, so the tty
  back end runs for real.
- Where FTDI's D2XX library or libftdi is installed, it is loaded and asked for
  devices; with none plugged in the link waits and says so once.

    python test_pclink_usb.py
"""

import os
import select
import socket
import sys
import tempfile
import threading
import time
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pclink  # noqa: E402
import pclink_usb  # noqa: E402
from pclink_usb import UsbDriver, UsbGone  # noqa: E402
from test_pclink import (Listener, PyServer, build_fixture, describe,  # noqa: E402
                         remove_tree, run_script, script_single, single_partitions)

WINDOWS = sys.platform == "win32"


class FakeDevice:
    """An FTDI chip on a socket: the other end is the scripted C64."""

    def __init__(self, sock, backend):
        self.sock = sock
        self.backend_obj = backend
        self.serial = b"FAKE0001"
        self.description = pclink_usb.IDE64_DESCRIPTION

    def read(self, n):
        if self.backend_obj.unplug.is_set():
            raise UsbGone("unplugged")
        r, _, _ = select.select([self.sock], [], [], pclink_usb.READ_POLL)
        if not r:
            return b""
        try:
            data = self.sock.recv(n)
        except OSError as exc:
            raise UsbGone(str(exc))
        if not data:
            raise UsbGone("the C64 end closed")
        return data

    def write(self, data):
        try:
            self.sock.sendall(bytes(data))
        except OSError as exc:
            raise UsbGone(str(exc))

    def purge(self):
        # FT_Purge drops what has reached the chip; what is still on the way stays
        self.sock.setblocking(False)
        try:
            while self.sock.recv(4096):
                pass
        except (BlockingIOError, OSError):
            pass
        finally:
            self.sock.setblocking(True)

    def set_event_char(self, ec, enable):
        self.backend_obj.event_chars.append(ec if enable else -1)

    def close(self):
        self.sock.close()


class FakeBackend:
    """A back end whose device 'appears' by connecting to a Listener."""

    name = "fake"

    def __init__(self, port, present=True):
        self.port = port
        self.present = present
        self.unplug = threading.Event()
        self.event_chars = []
        self.opens = 0

    def library(self):
        return True

    def open(self, device):
        if not self.present or self.unplug.is_set():
            return None, []
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(None)
        self.opens += 1
        return FakeDevice(sock, self), [(b"FAKE0001", pclink_usb.IDE64_DESCRIPTION, None)]


class UsbServer(PyServer):
    """test_pclink's PyServer with the USB driver over a fake back end."""

    def __init__(self, partitions, port, backend):
        super().__init__(partitions, port)
        self.backend = backend

    def start(self):
        server = pclink.PCLinkServer(self.partitions, log=self.log)
        self.driver = UsbDriver(None, log=self.log, stop=self.stop_event, backends=(self.backend,))
        self.thread = threading.Thread(target=pclink.run_link,
                                       args=(server, self.driver, self.stop_event), daemon=True)
        self.thread.start()


class SameAsTcp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pclink-usb-")

    def tearDown(self):
        remove_tree(self.tmp)

    def test_whole_session_matches_the_tcp_driver(self):
        fa = build_fixture(os.path.join(self.tmp, "tcp"))
        fb = build_fixture(os.path.join(self.tmp, "usb"))
        lst = Listener()
        try:
            tcp = run_script(PyServer(single_partitions(fa), lst.port), lst, script_single)
            backend = FakeBackend(lst.port)
            usb = run_script(UsbServer(single_partitions(fb), lst.port, backend), lst, script_single)
        finally:
            lst.close()
        self.assertEqual([s[0] for s in tcp], [s[0] for s in usb])
        for (label, a), (_, b) in zip(tcp, usb):
            with self.subTest(step=label):
                self.assertEqual(a, b, "%s: %s" % (label, describe(a, b)))
        self.assertGreaterEqual(backend.opens, 2)  # the script reconnects once


class Behaviour(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pclink-usb-")
        self.root = build_fixture(os.path.join(self.tmp, "fix"))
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

    def start(self, backend):
        srv = UsbServer(single_partitions(self.root), self.listener.port, backend)
        srv.start()
        self.servers.append(srv)
        return srv

    def accept(self):
        link = self.listener.accept()
        self.links.append(link)
        return link

    def test_unplug_ends_the_session_and_the_next_one_is_served(self):
        backend = FakeBackend(self.listener.port)
        srv = self.start(backend)
        c = self.accept()
        self.assertEqual(c.status()[1:3], b"73")
        backend.unplug.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and srv.driver.inited:
            time.sleep(0.05)
        self.assertFalse(srv.driver.inited)
        self.assertTrue(any("unplugged" in line for line in srv.log_lines), srv.log_lines)
        self.assertTrue(any("disconnected" in line for line in srv.log_lines), srv.log_lines)
        # Plugged in again: a new session, served
        backend.unplug.clear()
        c2 = self.accept()
        self.assertEqual(c2.status(b"I")[1:6], b"00, O")
        self.assertEqual(backend.opens, 2)

    def test_no_device_is_said_once_and_stop_is_quick(self):
        backend = FakeBackend(self.listener.port, present=False)
        srv = self.start(backend)
        time.sleep(2.5)  # three tries, one a second
        said = [line for line in srv.log_lines if "no usable USB device" in line]
        self.assertEqual(len(said), 1, srv.log_lines)
        t0 = time.monotonic()
        srv.stop()
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertFalse(srv.thread.is_alive())

    def test_stop_while_waiting_for_a_command(self):
        backend = FakeBackend(self.listener.port)
        srv = self.start(backend)
        self.accept()
        time.sleep(0.3)
        t0 = time.monotonic()
        srv.stop()
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertFalse(srv.thread.is_alive())

    def test_event_character_as_ideservd(self):
        backend = FakeBackend(self.listener.port)
        self.start(backend)
        c = self.accept()
        self.assertEqual(backend_wait(backend), [0x5a])  # waiting for a command
        # A normal-set save of three sectors: off for the first two, 0x5a for the last
        data = bytes(range(256)) * 6
        reply = c.save(1, b"EVT", data)
        self.assertEqual(reply[:1], b"\x80", reply)
        self.assertIn(-1, backend.event_chars)
        first_off = backend.event_chars.index(-1)
        self.assertEqual(backend.event_chars[first_off:first_off + 2], [-1, 0x5a])
        with open(os.path.join(self.root, "evt.prg"), "rb") as f:
            self.assertEqual(f.read(), data)

    def test_short_read_mid_command_times_out(self):
        backend = FakeBackend(self.listener.port)
        srv = self.start(backend)
        c = self.accept()
        c.send(b"N\x00HEL")  # half a command
        time.sleep(1.6)
        self.assertTrue(any("timeout" in line for line in srv.log_lines), srv.log_lines)
        # and the link goes on
        self.assertEqual(c.status(b"I")[1:6], b"00, O")


def backend_wait(backend, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not backend.event_chars:
        time.sleep(0.02)
    return list(backend.event_chars)


class BusyBackend:
    """D2XX's view of a device another program has open: listed, but with no name."""

    name = "busy"

    def library(self):
        return True

    def open(self, device):
        node = types.SimpleNamespace(Flags=pclink_usb.FT_FLAGS_OPENED)
        return None, [(b"", b"", node), (b"C3", b"FT232R USB UART", None)]


class Choice(unittest.TestCase):
    def test_device_in_use_is_named(self):
        dev, why = pclink_usb.open_device(None, (BusyBackend(),))
        self.assertIsNone(dev)
        self.assertIn("in use by another program", why)
        self.assertIn("ignored: C3 (FT232R USB UART)", why)
        driver = UsbDriver(backends=(BusyBackend(),))
        self.assertIsNone(driver.short_why())
        self.assertEqual(driver.initialize(), 1)
        self.assertEqual(driver.short_why(), "in use by another program")
        dev, why = pclink_usb.open_device(None, (FakeBackend(0, present=False),))
        self.assertEqual(why, "no usable USB device found for now")

    def test_pick_as_usb_c(self):
        ft = (b"A1", b"FT245R USB FIFO", 1)
        ide = (b"B2", b"IDE64 USB DEVICE", 2)
        other = (b"C3", b"FT232R USB UART", 3)
        self.assertIs(pclink_usb.pick([ft, ide, other], None), ide)
        self.assertIs(pclink_usb.pick([ft, other], None), ft)
        self.assertIsNone(pclink_usb.pick([other], None))
        self.assertIs(pclink_usb.pick([ft, ide, other], "C3"), other)  # a serial picks any
        self.assertIsNone(pclink_usb.pick([ft, ide], "ZZ"))

    def test_targets(self):
        self.assertEqual(pclink.usb_target("usb"), (True, None))
        self.assertEqual(pclink.usb_target("USB:FT1234"), (True, "FT1234"))
        self.assertEqual(pclink.usb_target("usb:/dev/ttyUSB0"), (True, "/dev/ttyUSB0"))
        self.assertEqual(pclink.usb_target("192.168.0.64"), (False, None))
        self.assertEqual(pclink.target_name("usb:FT1234"), "USB FT1234")
        self.assertEqual(pclink.target_name("10.0.0.1"), "10.0.0.1:64245")
        self.assertIsInstance(pclink.make_driver("usb"), UsbDriver)
        self.assertIsInstance(pclink.make_driver("10.0.0.1:99"), pclink.ViceDriver)


class RealLibraries(unittest.TestCase):
    """The FTDI libraries that are installed, with whatever is (not) plugged in."""

    def check_backend(self, backend):
        if not backend.library():
            self.skipTest("%s is not installed" % backend.name)
        dev, devices = backend.open("no-such-serial-number")
        self.assertIsNone(dev)
        self.assertIsInstance(devices, list)
        for serial, desc, _ in devices:
            self.assertIsInstance(serial, bytes)
            self.assertIsInstance(desc, bytes)

    def test_d2xx(self):
        self.check_backend(pclink_usb.D2xx)

    def test_libftdi(self):
        self.check_backend(pclink_usb.LibFtdi)

    def test_driver_without_a_device(self):
        lines = []
        drv = UsbDriver("no-such-serial-number", log=lambda level, text: lines.append(text))
        self.assertEqual(drv.initialize(), 1)
        self.assertEqual(drv.initialize(), 1)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("USB no-such-serial-number", lines[0])


@unittest.skipIf(WINDOWS, "pseudo terminals are a POSIX thing")
class TtyBackend(unittest.TestCase):
    """The tty back end on a pty, bridged to the scripted C64."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pclink-tty-")
        self.root = build_fixture(os.path.join(self.tmp, "fix"))
        self.listener = Listener()
        self.master, slave = os.openpty()
        self.path = os.ttyname(slave)
        os.close(slave)
        self.bridge_stop = threading.Event()

    def tearDown(self):
        self.bridge_stop.set()
        try:
            os.close(self.master)
        except OSError:
            pass
        self.listener.close()
        remove_tree(self.tmp)

    def bridge(self):
        sock = socket.create_connection(("127.0.0.1", self.listener.port))
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        def run():
            try:
                while not self.bridge_stop.is_set():
                    r, _, _ = select.select([self.master, sock], [], [], 0.1)
                    if self.master in r:
                        data = os.read(self.master, 4096)
                        if not data:
                            break
                        sock.sendall(data)
                    if sock in r:
                        data = sock.recv(4096)
                        if not data:
                            break
                        os.write(self.master, data)
            except OSError:
                pass
            sock.close()
        threading.Thread(target=run, daemon=True).start()

    def test_session_over_a_tty(self):
        lines = []
        stop = threading.Event()
        server = pclink.PCLinkServer(single_partitions(self.root), log=lambda l, t: lines.append(t))
        drv = UsbDriver(self.path, log=lambda l, t: lines.append(t), stop=stop,
                        backends=(pclink_usb.Tty,))
        self.assertEqual(drv.initialize(), 0, lines)
        self.assertEqual(drv.dev.backend, "tty")
        self.bridge()
        c = self.listener.accept()
        th = threading.Thread(target=server.serve, args=(drv, stop), daemon=True)
        th.start()
        try:
            self.assertEqual(c.status()[1:3], b"73")
            data = bytes((i * 7) & 0xff for i in range(3000))
            self.assertEqual(c.save(1, b"TTYSAVE", data)[:1], b"\x80")
            with open(os.path.join(self.root, "ttysave.prg"), "rb") as f:
                self.assertEqual(f.read(), data)
            reply = c.load(0, b"TTYSAVE")  # status, mode, length, then the sectors
            self.assertEqual(reply[:1], b"\x80")
            self.assertEqual(int.from_bytes(reply[2:6], "little"), len(data))
            self.assertIn(data[:512], reply)
        finally:
            stop.set()
            th.join(2)
            drv.shutdown()
            c.close()
        self.assertFalse(th.is_alive())


if __name__ == "__main__":
    unittest.main()
