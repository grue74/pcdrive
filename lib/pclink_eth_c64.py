#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The C64 side of PCLink over ethernet, for tests: plays IDEDOS with an RR-Net.

Each request goes out as one datagram, its data included. In the "port" form
(IDEDOS's) the first two bytes ride in the UDP source port and the rest is the
payload; in the "payload" form the source port's high byte is 0 and all of
the request is in the payload. Replies are datagrams from the server; after a
request we take what arrives until the line has been quiet for a moment.

The requests are what the M_ETHERNET branches of ideservd's normal.c and
compat.c read: no frame bytes and no CRC (a CRC command byte, bit 7 set, only
changes the command byte), and the data of a write in the same datagram:

    I/N   cmd, channel, name, NUL
    G     cmd, channel, address (3 bytes, 256-byte units), sectors (1..2)
    S/P   the same as G, then sectors * 512 bytes of data
    D     cmd, channel, length (4 bytes)
    O     cmd, channel, name, NUL
    R     cmd, channel, count (1 byte, 0 = 256)
    W     cmd, channel, count (1 byte), a byte the server ignores, the data
    C     cmd, channel

Two transports:

- Loopback (tests on one machine): plain UDP from 127.0.0.1. The server under
  test must accept that source and answer to our port (EthDriver's
  accept_from and reply_to).
- Raw (Linux, as root): real ethernet frames from IP 0.0.0.0 to
  255.255.255.255, exactly as the C64 sends them, and the answers taken from
  the multicast group 239.0.64.N. This one can test a stock ideservd -m eth.

    sudo python3 pclink_eth_c64.py --raw enp2s0 [--network N] [--form port|payload]

runs the built-in script and prints the transcript as JSON.
"""

import argparse
import json
import select
import socket
import struct
import sys
import time

SERVER_PORT = 64000
SECTOR = 512
CRC_BIT = 0x80


def _checksum(data):
    if len(data) % 2:
        data += b"\0"
    s = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    s = (s >> 16) + (s & 0xffff)
    s += s >> 16
    return ~s & 0xffff


def split_telegram(telegram, form):
    """(UDP source port, payload) for a request."""
    if form == "port" and len(telegram) >= 2 and telegram[0]:
        return telegram[0] << 8 | telegram[1], telegram[2:]
    return 0x00c8, telegram  # high byte 0: all in the payload


class LoopbackTransport:
    def __init__(self, server_port, form="port", host="127.0.0.1"):
        self.server = (host, server_port)
        self.form = form
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rx.bind((host, 0))
        self.reply_port = self.rx.getsockname()[1]
        self.host = host

    def send(self, telegram):
        sport, payload = split_telegram(telegram, self.form)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((self.host, sport))
            s.sendto(payload, self.server)
        finally:
            s.close()

    def recv(self, timeout):
        r, _, _ = select.select([self.rx], [], [], timeout)
        if not r:
            return None
        return self.rx.recvfrom(2048)[0]

    def close(self):
        self.rx.close()


class RawTransport:
    """Linux AF_PACKET: frames from 0.0.0.0, as the RR-Net sends them. Needs root."""

    SETTLE = 1.0  # after joining the group, before the first request

    def __init__(self, iface, network=0, form="port"):
        self.iface = iface
        self.form = form
        self.port = SERVER_PORT + network
        self.tx = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)
        self.tx.bind((iface, 0))
        self.mac = self.tx.getsockname()[4]
        group = socket.inet_ntoa(struct.pack("!I", 0xef004000 + network))
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.rx.bind(("", self.port))
        # the group on this card (struct ip_mreqn with the interface index)
        self.rx.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                           struct.pack("=4s4si", socket.inet_aton(group), bytes(4),
                                       socket.if_nametoindex(iface)))
        # The card's multicast filter (and an IGMP snooping switch) take a moment
        # after the join: an answer to a request sent at once is lost.
        time.sleep(self.SETTLE)
        self.ident = 1

    def send(self, telegram):
        sport, payload = split_telegram(telegram, self.form)
        udp = struct.pack("!HHHH", sport, self.port, 8 + len(payload), 0) + payload  # no checksum
        ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), self.ident & 0xffff, 0, 64, 17, 0,
                         bytes(4), b"\xff\xff\xff\xff")
        ip = ip[:10] + struct.pack("!H", _checksum(ip)) + ip[12:]
        self.ident += 1
        self.tx.send(b"\xff" * 6 + self.mac + b"\x08\x00" + ip + udp)

    def recv(self, timeout):
        deadline = time.monotonic() + timeout
        while True:
            left = max(0.0, deadline - time.monotonic())  # 0: one poll
            r, _, _ = select.select([self.rx], [], [], left)
            if not r:
                return None
            data, addr = self.rx.recvfrom(2048)
            if addr[0] != "0.0.0.0":  # our own broadcasts come back in on a second card
                return data

    def close(self):
        self.tx.close()
        self.rx.close()


def _cmd(base, crc):
    return base | CRC_BIT if crc else base


class EthC64:
    """Requests as IDEDOS sends them over ethernet; replies as lists of datagrams."""

    def __init__(self, transport, first=2.0, quiet=0.2):
        self.t = transport
        self.first = first
        self.quiet = quiet

    def exchange(self, telegram):
        while self.t.recv(0):  # nothing stale
            pass
        self.t.send(bytes(telegram))
        replies = []
        got = self.t.recv(self.first)
        while got is not None:
            replies.append(got)
            got = self.t.recv(self.quiet)
        return replies

    # normal set
    def status(self, cmd=b"", crc=False, channel=0x0f):
        return self.exchange(bytes((_cmd(0x49, crc), channel)) + cmd + b"\0")

    def open(self, channel, name, crc=False):
        return self.exchange(bytes((_cmd(0x4e, crc), channel)) + name + b"\0")

    def read(self, channel, address, sectors=1, crc=False):
        return self.exchange(bytes((_cmd(0x47, crc), channel)) + address.to_bytes(3, "little")
                             + bytes((sectors,)))

    def write(self, channel, address, data=b"", sectors=1, crc=False, padding=False, raw=False):
        """sectors * 512 bytes (data padded with zeros) after the header, in one datagram.

        padding sends "P" (same as "S" over ethernet); raw sends data as it is.
        """
        cmd = 0x50 if padding else _cmd(0x53, crc)
        if not raw:
            data = data + bytes(sectors * SECTOR - len(data))
        return self.exchange(bytes((cmd, channel)) + address.to_bytes(3, "little")
                             + bytes((sectors,)) + data)

    def close_channel(self, channel, length=0, crc=False):
        return self.exchange(bytes((_cmd(0x44, crc), channel)) + length.to_bytes(4, "little"))

    # compat set
    def copen(self, channel, name, crc=False):
        return self.exchange(bytes((_cmd(0x4f, crc), channel)) + name + b"\0")

    def cread(self, channel, n, crc=False):
        return self.exchange(bytes((_cmd(0x52, crc), channel, n & 0xff)))

    def cwrite(self, channel, data, crc=False):
        """The count goes in one byte: past 255 bytes only its low byte counts."""
        return self.exchange(bytes((_cmd(0x57, crc), channel, len(data) & 0xff, 0)) + data)

    def cclose(self, channel, crc=False):
        return self.exchange(bytes((_cmd(0x43, crc), channel)))


# --- what the replies mean (for tests) ---------------------------------------------

def status_text(reply):
    """The I reply: the length twice, then the text."""
    if len(reply) < 2 or reply[0] != reply[1] or len(reply) != 2 + reply[0]:
        raise ValueError("bad status reply %r" % reply)
    return reply[2:]


def open_reply(reply):
    """The N reply: (length, mode letter, status code)."""
    if len(reply) != 6:
        raise ValueError("bad open reply %r" % reply)
    return int.from_bytes(reply[:4], "little"), chr(reply[4]), reply[5] & 0x7f


def status_pair(reply):
    """A reply that is a status byte twice (D, refused G/S, S): the status code."""
    if len(reply) != 2 or reply[0] != reply[1] or not reply[0] & 0x80:
        raise ValueError("bad status reply %r" % reply)
    return reply[0] & 0x7f


def read_reply(reply, sectors):
    """The G reply: (data, status code)."""
    n = sectors * SECTOR
    if len(reply) != n + 2 or reply[n] != reply[n + 1]:
        raise ValueError("bad read reply of %d bytes" % len(reply))
    return reply[:n], reply[n] & 0x7f


def cread_reply(reply):
    """The R reply: (data, EOI status 0/0x40/0x42); the data comes backwards."""
    if len(reply) < 4:
        raise ValueError("bad compat read reply %r" % reply)
    n = reply[1] if reply[1] or not reply[0] else 256
    if reply[0] != (1 if n else 0) or len(reply) != 2 + n + (n & 1) + 2 or reply[-1] != reply[-2]:
        raise ValueError("bad compat read reply %r" % reply)
    return reply[2:2 + n][::-1], reply[-1]


def pair(reply):
    """A compat reply: the same byte twice."""
    if len(reply) != 2 or reply[0] != reply[1]:
        raise ValueError("bad compat reply %r" % reply)
    return reply[0]


BIG = bytes((i * 13 + 1) & 0xff for i in range(2048))
CRCDATA = bytes((i * 7 + 3) & 0xff for i in range(512))


def script(c):
    """The session both servers get; returns [(label, [reply hex, ...])].

    The share must hold hello.prg (300 bytes), data.seq and sub/inner.prg.
    In the payload form a 2-sector write does not fit in a telegram (1030 bytes
    of payload), so there the two sectors go one by one. The last request is
    one that fits in neither form; ideservd ignores it on Linux, but its Windows
    build drops and reopens the link (all channels closed, status 73 again).
    """
    steps = []

    def step(label, replies):
        steps.append((label, [r.hex() for r in replies]))

    S = SECTOR
    step("status 73", c.status())
    step("I", c.status(b"I"))
    step("status after I", c.status())
    # directory listings (before anything is written: they show the files)
    step("dir open", c.open(0, b"$"))
    step("dir sector 0", c.read(0, 0))
    step("dir close", c.close_channel(0))
    step("raw dir open", c.open(2, b"$"))
    step("raw dir sector 0", c.read(2, 0))
    step("raw dir close", c.close_channel(2))
    step("partition list open", c.open(0, b"$=P"))
    step("partition list sector 0", c.read(0, 0))
    step("partition list close", c.close_channel(0))
    step("compat dir open", c.copen(0, b"$"))
    step("compat dir read 99", c.cread(0, 99))
    step("compat dir read 256", c.cread(0, 0))
    step("compat dir close", c.cclose(0))
    # reading a file, short sectors
    step("open HELLO", c.open(2, b"HELLO"))
    step("read HELLO 1 sector", c.read(2, 0))
    step("read HELLO 2 sectors", c.read(2, 0, 2))
    step("close HELLO", c.close_channel(2))
    # writing: S with 1 and 2 sectors, P, a refused 3-sector header, a too long telegram
    step("open NEW for writing", c.open(3, b"NEW,P,W"))
    step("write NEW sector 0", c.write(3, 0, BIG[:S]))
    if getattr(c.t, "form", "port") == "port":
        step("write NEW sectors 1-2", c.write(3, 2, BIG[S:3 * S], sectors=2))
    else:
        step("write NEW sector 1", c.write(3, 2, BIG[S:2 * S]))
        step("write NEW sector 2", c.write(3, 4, BIG[2 * S:3 * S]))
    step("write NEW sector 3 (P)", c.write(3, 6, BIG[3 * S:], padding=True))
    step("write 3 sectors (refused)", c.write(3, 8, b"", sectors=3, raw=True))
    step("write 0 sectors (refused)", c.write(3, 8, b"", sectors=0, raw=True))
    step("close NEW with length", c.close_channel(3, 1800))
    # reading it back: 2 sectors, 1 sector, a short 2-sector read, refused counts
    step("open NEW", c.open(4, b"NEW"))
    step("read NEW sectors 0-1", c.read(4, 0, 2))
    step("read NEW sector 2", c.read(4, 4))
    step("read NEW sectors 3-4 (short)", c.read(4, 6, 2))
    step("read 3 sectors (refused)", c.read(4, 0, 3))
    step("read 0 sectors (refused)", c.read(4, 0, 0))
    step("write to a read channel", c.write(4, 0, BIG[:S]))
    step("close NEW", c.close_channel(4))
    step("read a closed channel", c.read(9, 0))
    step("write a closed channel", c.write(9, 0, BIG[:S]))
    step("status after", c.status())
    # CRC command bytes (bit 7): the same requests otherwise
    step("CRC status", c.status(b"", crc=True))
    step("CRC open", c.open(5, b"HELLO", crc=True))
    step("CRC read", c.read(5, 0, crc=True))
    step("CRC close", c.close_channel(5, crc=True))
    step("CRC open write", c.open(5, b"CRCW,S,W", crc=True))
    step("CRC write", c.write(5, 0, CRCDATA, crc=True))
    step("CRC close with length", c.close_channel(5, 400, crc=True))
    # the command channel
    step("MD", c.status(b"MD:SUB2"))
    step("CD", c.status(b"CD:SUB2"))
    step("CD back", c.status(b"CD:" + bytes((0x5f,))))
    step("RD", c.status(b"RD:SUB2"))
    step("CD SUB", c.status(b"CD:SUB"))
    step("dir of SUB", c.open(0, b"$"))
    step("dir of SUB sector 0", c.read(0, 0))
    step("dir of SUB close", c.close_channel(0))
    step("CD root", c.status(b"CD//"))
    step("open existing for writing", c.open(3, b"HELLO,P,W"))
    step("status after exists", c.status())
    step("missing file", c.open(8, b"NOPE"))
    step("status after missing", c.status())
    step("scratch DATA", c.status(b"S:DATA"))
    step("scratch nothing", c.status(b"S:NOPE"))
    # compat set: reads with odd and even counts, 0 meaning 256
    step("compat open", c.copen(6, b"HELLO"))
    step("compat read 151", c.cread(6, 151))
    step("compat read 256 (short)", c.cread(6, 0))
    step("compat read at end", c.cread(6, 10))
    step("compat close", c.cclose(6))
    step("compat open write", c.copen(7, b"CNEW,P,W"))
    step("compat write 200", c.cwrite(7, BIG[:200]))
    step("compat write 255", c.cwrite(7, BIG[200:455]))
    step("compat write 300 (low byte counts)", c.cwrite(7, BIG[455:755]))
    step("compat write 0", c.cwrite(7, b""))
    step("compat close write", c.cclose(7))
    step("compat open CNEW", c.copen(8, b"CNEW"))
    step("compat read CNEW 256", c.cread(8, 0))
    step("compat read CNEW rest", c.cread(8, 0))
    step("compat close CNEW", c.cclose(8))
    step("compat append", c.copen(8, b"CNEW,P,A"))
    step("compat append write", c.cwrite(8, b"APPENDED"))
    step("compat append close", c.cclose(8))
    # compat with CRC command bytes
    step("compat CRC open write", c.copen(9, b"CCRC,S,W", crc=True))
    step("compat CRC write", c.cwrite(9, CRCDATA[:100], crc=True))
    step("compat CRC close", c.cclose(9, crc=True))
    step("compat CRC open", c.copen(9, b"CCRC", crc=True))
    step("compat CRC read", c.cread(9, 77, crc=True))
    step("compat CRC close read", c.cclose(9, crc=True))
    # compat command channel: open 15, commands written to it, status read from it
    step("compat open 15", c.copen(15, b""))
    step("compat read 15", c.cread(15, 0))
    step("compat write MD", c.cwrite(15, b"MD:CSUB\r"))
    step("compat read 15 after MD", c.cread(15, 0))
    step("compat write RD", c.cwrite(15, b"RD:CSUB"))
    step("compat read 15 after RD", c.cread(15, 0))
    step("compat open 15 with command", c.copen(15, b"I"))
    step("compat read 15 after I", c.cread(15, 0))
    step("compat close 15", c.cclose(15))
    # compat errors
    step("compat read a closed channel", c.cread(10, 10))
    step("compat write a closed channel", c.cwrite(10, b"xx"))
    step("compat open missing", c.copen(10, b"NOPE"))
    step("compat open existing for writing", c.copen(10, b"HELLO,P,W"))
    step("compat open no name", c.copen(10, b""))
    step("status at end", c.status())
    step("too long telegram (ignored)", c.write(3, 8, bytes(2 * S + 1), sectors=2, raw=True))
    step("status after too long telegram", c.status())
    return steps


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--raw", metavar="IFACE", help="send real frames on this card (root)")
    ap.add_argument("--loopback", type=int, metavar="PORT", help="send to 127.0.0.1:PORT")
    ap.add_argument("--network", type=int, default=0)
    ap.add_argument("--form", choices=("port", "payload"), default="port")
    a = ap.parse_args()
    if a.raw:
        t = RawTransport(a.raw, a.network, a.form)
    elif a.loopback:
        t = LoopbackTransport(a.loopback, a.form)
    else:
        ap.error("give --raw IFACE or --loopback PORT")
    try:
        json.dump(script(EthC64(t)), sys.stdout, indent=0)
    finally:
        t.close()
    print()


if __name__ == "__main__":
    main()
