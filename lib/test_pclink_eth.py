#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for pclink_eth.py and the ethernet branches of pclink.py.

No C64 or RR-Net is needed:

- parse_eth_target() and EthDriver.take(), the way a telegram becomes the
  command bytes (source port form and payload form).
- The scripted session of pclink_eth_c64.py runs over loopback UDP against
  EthDriver and PCLinkServer, and every reply is checked by what it means:
  status texts, open replies, sector data, the files written, the refusal of
  3 sectors, the compat set with its backwards data. Windows reserves some
  UDP source ports that the CRC commands would need in the port form
  (netsh int ipv4 show excludedportrange protocol=udp), so there the session
  uses the payload form. Elsewhere the port form runs, and the payload form
  too where a source port below 256 may be bound (Linux: as root).
- With PCLINK_ETH_REMOTE=user@host:IFACE (a Linux machine on this network
  where sudo works through the forwarded ssh agent), the same session is
  played from that machine as real ethernet frames from 0.0.0.0, answered by
  multicast, and checked the same way. UDP port 64000 must be free here.

    python test_pclink_eth.py
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pclink  # noqa: E402
import pclink_eth  # noqa: E402
from pclink_eth import EthDriver, parse_eth_target  # noqa: E402
from pclink_eth_c64 import (BIG, CRCDATA, EthC64, LoopbackTransport, cread_reply,  # noqa: E402
                            open_reply, pair, read_reply, script, status_pair, status_text)

WINDOWS = sys.platform == "win32"
SSH = "C:/Windows/System32/OpenSSH/ssh.exe" if WINDOWS else "ssh"
SCP = "C:/Windows/System32/OpenSSH/scp.exe" if WINDOWS else "scp"
HELLO = bytes(range(256)) + bytes(44)


def build_fixture(root):
    os.makedirs(os.path.join(root, "sub"))
    with open(os.path.join(root, "hello.prg"), "wb") as f:
        f.write(HELLO)
    with open(os.path.join(root, "data.seq"), "wb") as f:
        f.write(b"some sequential data\r")
    with open(os.path.join(root, "sub", "inner.prg"), "wb") as f:
        f.write(b"\x01\x08inner")


def partitions(root):
    return pclink.partitions_from_shares([types.SimpleNamespace(name="partition 1", root=root)], True)


def files(root):
    """{lower case name: bytes} of the files in root (not below)."""
    out = {}
    for n in os.listdir(root):
        p = os.path.join(root, n)
        if os.path.isfile(p):
            with open(p, "rb") as f:
                out[n.lower()] = f.read()
    return out


class Parse(unittest.TestCase):
    def test_targets(self):
        self.assertEqual(parse_eth_target("eth"), (True, 0, None))
        self.assertEqual(parse_eth_target(" ETH "), (True, 0, None))
        self.assertEqual(parse_eth_target("eth:3"), (True, 3, None))
        self.assertEqual(parse_eth_target("eth:0x10"), (True, 16, None))
        self.assertEqual(parse_eth_target("eth@192.168.0.110"), (True, 0, "192.168.0.110"))
        self.assertEqual(parse_eth_target("eth:2@10.0.0.1"), (True, 2, "10.0.0.1"))
        self.assertEqual(parse_eth_target("eth@"), (True, 0, None))
        for other in ("usb", "ethernet.local", "eth0.example", "192.168.0.64", "host:64245"):
            self.assertEqual(parse_eth_target(other), (False, 0, None), other)
        for bad in ("eth:256", "eth:-1", "eth:x", "eth@not.an.address", "eth:1:2"):
            with self.assertRaises(ValueError, msg=bad):
                parse_eth_target(bad)

    def test_target_name_and_driver(self):
        self.assertEqual(pclink.target_name("eth:5"), "ethernet network 5")
        self.assertEqual(pclink.target_name("eth@10.0.0.1"), "ethernet network 0 on 10.0.0.1")
        d = pclink.make_driver("eth:7")
        self.assertIsInstance(d, EthDriver)
        self.assertEqual((d.mode, d.port, d.reply_to), (pclink.M_ETHERNET, 64007, ("239.0.64.7", 64007)))


class Take(unittest.TestCase):
    """A telegram becomes the bytes the handlers read."""

    def test_port_form(self):
        d = EthDriver()
        d.take(b"\x00\x02\x00\x01", 0x470f)  # G, channel 15: address 0x020000, 1 sector
        self.assertEqual(d.done(), pclink.DRIVER_SUCCESS)
        self.assertEqual(d.getb(1), 0x47)
        self.assertEqual(d.getbytes(5), b"\x0f\x00\x02\x00\x01")
        self.assertEqual(d.getb(0), pclink.EOF)
        self.assertEqual(d.done(), pclink.DRIVER_SUCCESS)

    def test_payload_form(self):
        d = EthDriver()
        d.take(b"\x49\x0fI\x00", 0x00c8)  # high byte 0: all in the payload
        self.assertEqual(d.getb(1), 0x49)
        self.assertEqual(d.getb(0), 0x0f)
        self.assertEqual(d.getbytes(2), b"I\x00")
        self.assertEqual(d.getb(0), pclink.EOF)

    def test_short_read_fails_the_command(self):
        d = EthDriver()
        d.take(b"\x00", 0x4405)  # D needs 5 bytes after the command
        self.assertEqual(d.getb(1), 0x44)
        self.assertEqual(d.getbytes(5), b"\x05\x00\x00\x00\x00")
        self.assertEqual(d.done(), pclink.DRIVER_EIO)
        d.take(b"\x05\x00\x00\x00\x00", 0x00c8)  # the next telegram starts afresh
        self.assertEqual(d.done(), pclink.DRIVER_SUCCESS)

    def test_reply_buffer_limit(self):
        d = EthDriver()
        d.take(b"", 0x4700)
        d.sendbytes(bytes(1030))
        self.assertEqual(d.done(), pclink.DRIVER_SUCCESS)
        d.sendb(0)
        self.assertEqual(d.done(), pclink.DRIVER_EIO)  # one byte too many: not sent


def check_session(test, steps, root, form):
    """The script() transcript, checked by meaning; root is the share afterwards."""
    got = {}
    for label, replies in steps:
        test.assertNotIn(label, got, "duplicate step label")
        got[label] = [bytes.fromhex(r) for r in replies]

    def one(label):
        replies = got[label]
        test.assertEqual(len(replies), 1, "%s: %d replies" % (label, len(replies)))
        return replies[0]

    def text(label):
        return status_text(one(label))

    def ok_text(label):
        t = text(label)
        test.assertTrue(t.startswith(b"00,"), "%s: %r" % (label, t))

    def status(label, code):
        test.assertEqual(status_pair(one(label)), code, label)

    def opened(label, mode="R", code=0):
        length, m, st = open_reply(one(label))
        test.assertEqual((m, st), (mode, code), label)
        return length

    S = 512
    test.assertTrue(text("status 73").startswith(b"73,"))
    test.assertIn(b"PCDRIVE", text("status 73"))
    ok_text("status after I")
    # listings
    test.assertEqual(opened("dir open"), 5 * 32)  # header, 3 entries, blocks used
    data, st = read_reply(one("dir sector 0"), 1)
    test.assertEqual(st, 0)
    for name in (b"HELLO", b"DATA", b"SUB"):
        test.assertIn(name, data)
    status("dir close", 0)
    test.assertEqual(opened("raw dir open"), 33 + 3 * 32)  # a 33-byte header, 3 entries
    data, _ = read_reply(one("raw dir sector 0"), 1)
    test.assertIn(b"HELLO", data)
    test.assertEqual(opened("partition list open"), 3 * 32)
    data, _ = read_reply(one("partition list sector 0"), 1)
    test.assertIn(b"PARTITION 1", data)
    test.assertEqual(pair(one("compat dir open")), pclink.OPEN_RONLY)
    first, st = cread_reply(one("compat dir read 99"))
    test.assertEqual((len(first), st), (99, 0))
    rest, st = cread_reply(one("compat dir read 256"))
    test.assertEqual((len(rest), st), (5 * 32 - 99, 0x42))  # header, 3 entries, blocks used
    test.assertIn(b"HELLO", first + rest)
    test.assertIn(b"BLOCKS USED", rest)
    test.assertEqual(pair(one("compat dir close")), 0)
    # reading HELLO: one sector, then two (short, padded with zeros)
    test.assertEqual(opened("open HELLO"), len(HELLO))
    test.assertEqual(read_reply(one("read HELLO 1 sector"), 1), (HELLO + bytes(S - 300), 0))
    test.assertEqual(read_reply(one("read HELLO 2 sectors"), 2), (HELLO + bytes(2 * S - 300), 0))
    status("close HELLO", 0)
    # writing NEW
    test.assertEqual(opened("open NEW for writing", "W"), 0)
    status("write NEW sector 0", 0)
    if form == "port":
        status("write NEW sectors 1-2", 0)
    else:  # 2 sectors don't fit in the payload form: one by one
        status("write NEW sector 1", 0)
        status("write NEW sector 2", 0)
    status("write NEW sector 3 (P)", 0)
    status("write 3 sectors (refused)", pclink.ER_WRITE_ERROR)
    status("write 0 sectors (refused)", pclink.ER_WRITE_ERROR)
    status("close NEW with length", 0)
    new = BIG[:1800]
    # reading NEW back
    test.assertEqual(opened("open NEW"), 1800)
    test.assertEqual(read_reply(one("read NEW sectors 0-1"), 2), (new[:2 * S], 0))
    test.assertEqual(read_reply(one("read NEW sector 2"), 1), (new[2 * S:3 * S], 0))
    test.assertEqual(read_reply(one("read NEW sectors 3-4 (short)"), 2),
                     (new[3 * S:] + bytes(5 * S - 1800), 0))
    status("read 3 sectors (refused)", pclink.ER_READ_ERROR)
    status("read 0 sectors (refused)", pclink.ER_READ_ERROR)
    status("write to a read channel", pclink.ER_NO_CHANNEL)
    status("close NEW", 0)
    status("read a closed channel", pclink.ER_NO_CHANNEL)
    status("write a closed channel", pclink.ER_NO_CHANNEL)
    ok_text("status after")
    # CRC command bytes
    ok_text("CRC status")
    test.assertEqual(opened("CRC open"), len(HELLO))
    test.assertEqual(read_reply(one("CRC read"), 1)[0][:300], HELLO)
    status("CRC close", 0)
    opened("CRC open write", "W")
    status("CRC write", 0)
    status("CRC close with length", 0)
    # command channel
    for label in ("MD", "CD", "CD back", "CD SUB", "CD root"):
        ok_text(label)
    test.assertTrue(text("RD").startswith(b"01, FILES SCRATCHED,001,"))
    opened("dir of SUB")
    test.assertIn(b"INNER", read_reply(one("dir of SUB sector 0"), 1)[0])
    status("dir of SUB close", 0)
    test.assertEqual(opened("open existing for writing", "W", pclink.ER_FILE_EXISTS), 0)
    ok_text("status after exists")  # the N reply carries the error; the channel keeps 00
    test.assertEqual(opened("missing file", "R", pclink.ER_FILE_NOT_FOUND), 0)
    ok_text("status after missing")
    test.assertTrue(text("scratch DATA").startswith(b"01, FILES SCRATCHED,001,"))
    test.assertTrue(text("scratch nothing").startswith(b"01, FILES SCRATCHED,000,"))
    # compat reads: data backwards on the wire, odd counts padded
    test.assertEqual(pair(one("compat open")), pclink.OPEN_RONLY)
    test.assertEqual(len(one("compat read 151")), 2 + 151 + 1 + 2)
    test.assertEqual(cread_reply(one("compat read 151")), (HELLO[:151], 0))
    test.assertEqual(cread_reply(one("compat read 256 (short)")), (HELLO[151:], 0x42))
    test.assertEqual(cread_reply(one("compat read at end")), (b"", 0x42))
    test.assertEqual(pair(one("compat close")), 0)
    # compat writes: one-byte counts
    test.assertEqual(pair(one("compat open write")), pclink.OPEN_WONLY)
    for label in ("compat write 200", "compat write 255", "compat write 300 (low byte counts)",
                  "compat write 0", "compat close write"):
        test.assertEqual(pair(one(label)), 0, label)
    cnew = BIG[:455] + BIG[455:455 + 44]
    test.assertEqual(pair(one("compat open CNEW")), pclink.OPEN_RONLY)
    test.assertEqual(cread_reply(one("compat read CNEW 256")), (cnew[:256], 0))
    test.assertEqual(cread_reply(one("compat read CNEW rest")), (cnew[256:], 0x42))
    test.assertEqual(pair(one("compat append")), pclink.OPEN_WONLY)
    test.assertEqual(pair(one("compat append write")), 0)
    test.assertEqual(pair(one("compat append close")), 0)
    test.assertEqual(pair(one("compat CRC open write")), pclink.OPEN_WONLY)
    test.assertEqual(pair(one("compat CRC write")), 0)
    test.assertEqual(pair(one("compat CRC open")), pclink.OPEN_RONLY)
    test.assertEqual(cread_reply(one("compat CRC read")), (CRCDATA[:77], 0))
    # compat command channel
    test.assertEqual(pair(one("compat open 15")), pclink.OPEN_STATUS)
    for label, code in (("compat read 15", b"01, FILES SCRATCHED,000,"),  # from S:NOPE
                        ("compat read 15 after MD", b"00,"),
                        ("compat read 15 after RD", b"01,")):
        t, st = cread_reply(one(label))
        test.assertTrue(t.startswith(code) and t.endswith(b"\r"), "%s: %r" % (label, t))
        test.assertEqual(st, 0x42, label)
    test.assertEqual(pair(one("compat write MD")), 0)
    test.assertEqual(pair(one("compat write RD")), 0)
    test.assertEqual(pair(one("compat open 15 with command")), pclink.OPEN_STATUS)
    test.assertTrue(cread_reply(one("compat read 15 after I"))[0].startswith(b"00,"))
    test.assertEqual(pair(one("compat close 15")), 0)
    # compat errors
    test.assertEqual(one("compat read a closed channel"), b"\0\0")
    test.assertEqual(pair(one("compat write a closed channel")), 2)
    test.assertEqual(pair(one("compat open missing")), pclink.OPEN_ERR)
    test.assertEqual(pair(one("compat open existing for writing")), pclink.OPEN_ERR)
    test.assertEqual(pair(one("compat open no name")), pclink.OPEN_ERR)
    test.assertTrue(text("status at end").startswith(b"63,"))
    test.assertEqual(got["too long telegram (ignored)"], [])
    # ignored: the link stays up and keeps its state
    test.assertTrue(text("status after too long telegram").startswith(b"63,"))
    # what is on the PC afterwards
    test.assertEqual(files(root), {
        "hello.prg": HELLO,
        "new.prg": new,
        "crcw.seq": CRCDATA[:400],
        "cnew.prg": cnew + b"APPENDED",
        "ccrc.seq": CRCDATA[:100],
    })
    test.assertEqual(sorted(n.lower() for n in os.listdir(root)
                            if os.path.isdir(os.path.join(root, n))), ["sub"])


class Loopback(unittest.TestCase):
    """The scripted session over loopback UDP: EthDriver and the ethernet branches."""

    def run_form(self, form, network):
        root = tempfile.mkdtemp(prefix="pclink-eth-")
        try:
            share = os.path.join(root, "share")
            build_fixture(share)
            t = LoopbackTransport(pclink_eth.SERVER_PORT + network, form)
            stop = threading.Event()
            log = []
            server = pclink.PCLinkServer(partitions(share), log=lambda level, text: log.append(text))
            driver = EthDriver(network, log=lambda level, text: log.append(text), stop=stop,
                               accept_from="127.0.0.1", reply_to=("127.0.0.1", t.reply_port),
                               bind_address="127.0.0.1")
            thread = threading.Thread(target=pclink.run_link, args=(server, driver, stop), daemon=True)
            thread.start()
            try:
                steps = script(EthC64(t, first=1.0, quiet=0.02))
            finally:
                stop.set()
                thread.join(5)
                t.close()
            self.assertFalse(thread.is_alive())
            self.assertTrue(any("listening on UDP port %d" % (64000 + network) in x for x in log), log)
            check_session(self, steps, share, form)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_payload_form(self):
        # The payload form sends from a port below 256: privileged on Linux.
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", 0x00c8))
        except PermissionError:
            self.skipTest("UDP source ports below 256 need root here")
        finally:
            probe.close()
        self.run_form("payload", 211)

    @unittest.skipIf(WINDOWS, "Windows reserves some of the UDP source ports the port form needs")
    def test_port_form(self):
        self.run_form("port", 212)


REMOTE = os.environ.get("PCLINK_ETH_REMOTE")


@unittest.skipUnless(REMOTE, "set PCLINK_ETH_REMOTE=user@host:IFACE to play the C64 from a "
                             "Linux machine on this network")
class Remote(unittest.TestCase):
    """Real frames from 0.0.0.0 on the network, answered by multicast."""

    def run_form(self, form):
        host, _, iface = REMOTE.rpartition(":")
        subprocess.run([SSH, "-o", "BatchMode=yes", host, "mkdir -p pclink-eth"], check=True,
                       capture_output=True)
        subprocess.run([SCP, "-q"] + [os.path.join(HERE, n) for n in
                                      ("pclink.py", "pclink_c64.py", "pclink_eth_c64.py")]
                       + [host + ":pclink-eth/"], check=True, capture_output=True)
        root = tempfile.mkdtemp(prefix="pclink-eth-")
        try:
            share = os.path.join(root, "share")
            build_fixture(share)
            stop = threading.Event()
            server = pclink.PCLinkServer(partitions(share))
            driver = EthDriver(0, stop=stop)
            thread = threading.Thread(target=pclink.run_link, args=(server, driver, stop), daemon=True)
            thread.start()
            try:
                r = subprocess.run([SSH, "-A", "-o", "BatchMode=yes", host,
                                    "sudo python3 pclink-eth/pclink_eth_c64.py --raw %s --form %s"
                                    % (iface, form)], capture_output=True, text=True, timeout=600)
            finally:
                stop.set()
                thread.join(5)
            self.assertEqual(r.returncode, 0, r.stderr)
            check_session(self, json.loads(r.stdout), share, form)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_port_form(self):
        self.run_form("port")

    def test_payload_form(self):
        self.run_form("payload")


if __name__ == "__main__":
    unittest.main()
