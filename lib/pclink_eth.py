# SPDX-License-Identifier: GPL-2.0-or-later
"""PCLink over ethernet: an ETH64, TFE or RR-Net on the C64, for pclink.py.

A Python translation of eth.c from ideservd 0.35i:

    Written by Kajtar Zsolt <soci@c64.rulez.org>

    This file is part of IDEDOS the IDE64 disk operating system.
    This program is free software; you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation; either version 2 of the License, or
    (at your option) any later version.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU General Public License for more details.

How the link works (IDEDOS "PCLink over ethernet"):

- The C64 has no IP address. It sends each command as one UDP broadcast
  from 0.0.0.0 to port 64000 + N, where N is the network address from the
  IDEDOS setup (0 unless several C64s share a network).
- The UDP source port carries the first two bytes of the command (when its
  high byte is not 0); the datagram carries the rest. Everything one command
  needs, its data included, is in that one datagram.
- The PC answers each flush with one datagram to the multicast group
  239.0.64.N, port 64000 + N, sent out of the network card the command came in
  on. At most 1030 bytes; a reply that would be longer is dropped (EIO). So
  a request reads or writes at most 2 sectors (more are refused), and a
  command datagram longer than 1028 bytes is ignored.
- The requests have no frame bytes or CRC, and several replies are laid out
  differently from the other links (see the M_ETHERNET branches in pclink.py).
- Nothing is resent or checksummed: use a cable or a quiet wired network.

Where the operating system tells which card a datagram came in on (Linux:
IP_PKTINFO), the answer goes out of that card, as in ideservd. Elsewhere
(Windows: Python has no recvmsg there; macOS) it goes out of the card with
the address given, or else the one the default route uses: ideservd's -i.
"""

import select
import socket
import struct
import sys
import threading

from pclink import DRIVER_EIO, DRIVER_ENODEV, DRIVER_SUCCESS, EOF, Driver

M_ETHERNET = "eth"
SERVER_PORT = 64000
MULTICAST_ADDR = 0xef004000   # 239.0.64.0
BUF_SIZE = 1030               # ebufi, ebufo
POLL = 0.25                   # wait() checks stop this often

LINUX = sys.platform.startswith("linux")
IP_PKTINFO = getattr(socket, "IP_PKTINFO", 8 if LINUX else None)


def default_interface_address():
    """The address the default route leaves from; sends nothing."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def parse_eth_target(spec):
    """"eth[:N][@ADDRESS]" -> (True, N, ADDRESS or None); else (False, 0, None).

    N is the IDEDOS network address, 0..255 (decimal or 0x hex). ADDRESS is this
    PC's address on the network the C64 is on.
    """
    text = spec.strip()
    if text.lower() != "eth" and text[:4].lower() not in ("eth:", "eth@"):
        return False, 0, None
    rest = text[3:]
    address = None
    if "@" in rest:
        rest, _, address = rest.partition("@")
        address = address.strip() or None
        if address is not None:
            try:
                socket.inet_aton(address)
            except OSError:
                raise ValueError("bad address in %r" % spec)
    network = 0
    if rest.startswith(":"):
        try:
            network = int(rest[1:].strip(), 0)
        except ValueError:
            raise ValueError("bad network number in %r" % spec)
        if not 0 <= network <= 255:
            raise ValueError("the network number must be 0..255 in %r" % spec)
    elif rest:
        raise ValueError("bad ethernet target %r" % spec)
    return True, network, address


class EthDriver(Driver):
    """eth.c: PCLink over UDP to an ETH64/TFE/RR-Net on the C64.

    accept_from and reply_to are for tests: the C64 sends from 0.0.0.0 and is
    answered by multicast; a test on one machine can do neither.
    """

    mode = M_ETHERNET
    name = "ETH"

    def __init__(self, network=0, address=None, log=None, stop=None,
                 accept_from="0.0.0.0", reply_to=None, bind_address=""):
        self.network = network & 0xff
        self.address = address
        self.log = log or (lambda level, text: None)
        self.stop = stop or threading.Event()
        self.accept_from = accept_from
        self.port = SERVER_PORT + self.network
        group = socket.inet_ntoa(struct.pack("!I", MULTICAST_ADDR + self.network))
        self.reply_to = reply_to or (group, self.port)
        self.bind_address = bind_address
        self.sock = None
        self.inited = False
        self.errno = DRIVER_EIO
        self.ibuf = b""
        self.ip = 0
        self.il = 0
        self.obuf = bytearray()
        self.pktinfo = False
        self.if_cache = None
        self.peer_logged = False

    def where(self):
        return "ethernet network %d" % self.network + (" on %s" % self.address if self.address else "")

    # --- setting up -------------------------------------------------------------

    def _multicast_if_address(self, addr):
        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(addr))

    def _multicast_if_index(self, ifindex):
        # struct ip_mreqn: multiaddr, address, ifindex (Linux)
        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                             struct.pack("=4s4si", bytes(4), bytes(4), ifindex))

    def initialize(self):
        self.errno = DRIVER_EIO
        self.inited = False
        self.if_cache = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        except OSError as exc:
            self.log(1, "PCLink: cannot open socket: %s" % exc)
            return 1
        self.sock = sock
        try:
            # No SO_REUSEADDR (ideservd sets it): with it a second server, say a stock
            # ideservd, would share the port without a word and both would answer.
            self.pktinfo = bool(IP_PKTINFO and hasattr(sock, "recvmsg"))
            if self.pktinfo:
                sock.setsockopt(socket.IPPROTO_IP, IP_PKTINFO, 1)
            sock.bind((self.bind_address, self.port))
        except OSError as exc:
            self.log(1, "PCLink: cannot listen on UDP port %d: %s" % (self.port, exc))
            sock.close()
            self.sock = None
            return 1
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
            if self.address:
                self._multicast_if_address(self.address)
            elif not self.pktinfo:
                guess = default_interface_address()
                if guess:
                    self._multicast_if_address(guess)
                    self.log(1, "PCLink: answering the C64 from %s (give eth@ADDRESS for "
                                "another network card)" % guess)
        except OSError as exc:
            self.log(1, "PCLink: setting the multicast interface failed: %s" % exc)
            sock.close()
            self.sock = None
            return 1
        self.log(1, "PCLink: listening on UDP port %d for a C64 on ethernet" % self.port)
        self.ibuf, self.ip, self.il = b"", 0, 0
        self.obuf = bytearray()
        self.inited = True
        return 0

    # --- input ------------------------------------------------------------------

    def _receive(self):
        """One datagram: (data, source address, source port, ifindex or None, local addr or None)."""
        if self.pktinfo:
            data, anc, flags, addr = self.sock.recvmsg(BUF_SIZE - 2 + 1, socket.CMSG_SPACE(12))
            ifindex = local = dest = None
            for level, kind, cdata in anc:
                if level == socket.IPPROTO_IP and kind == IP_PKTINFO and len(cdata) >= 12:
                    ifindex, spec_dst, ipi_addr = struct.unpack("=i4s4s", cdata[:12])
                    local = socket.inet_ntoa(spec_dst)
                    dest = socket.inet_ntoa(ipi_addr)
            if flags & getattr(socket, "MSG_CTRUNC", 0):
                raise OSError("control data truncated")
            if len(data) > BUF_SIZE - 2:
                return None  # MSG_TRUNC: too long, skipped
            return data, addr[0], addr[1], ifindex, local, dest
        data, addr = self.sock.recvfrom(BUF_SIZE - 2 + 1)
        if len(data) > BUF_SIZE - 2:
            return None
        return data, addr[0], addr[1], None, None, None

    def _wanted(self, got):
        """eth.c's filter: from the C64 (0.0.0.0), sent as a broadcast, on our card."""
        data, src, sport, ifindex, local, dest = got
        if src != self.accept_from:
            return False
        if ifindex is None:
            return True
        if dest is not None and dest != "255.255.255.255" and self.accept_from == "0.0.0.0":
            return False
        if ifindex != self.if_cache:
            if self.address:
                if local != self.address:
                    return False
            else:
                self._multicast_if_index(ifindex)
            self.if_cache = ifindex
        return True

    def take(self, data, source_port):
        """A command datagram: the source port holds its first two bytes unless its high byte is 0."""
        self.ibuf = bytes(((source_port >> 8) & 0xff, source_port & 0xff)) + data
        self.ip = 0 if self.ibuf[0] else 2
        self.il = len(data) + 2
        self.errno = DRIVER_SUCCESS

    def wait(self, ec):
        if not self.inited:
            return DRIVER_ENODEV
        self.ibuf, self.ip, self.il = b"", 0, 0
        while True:
            try:
                r, _, _ = select.select([self.sock], [], [], POLL)
            except (OSError, ValueError):
                return DRIVER_EIO
            if self.stop.is_set():
                return DRIVER_EIO
            if not r:
                continue
            try:
                got = self._receive()
            except OSError as exc:
                # Windows: 10054 is an ICMP port-unreachable echo; 10040 (WSAEMSGSIZE)
                # a datagram longer than the buffer, which eth.c skips as well.
                if getattr(exc, "winerror", None) in (10054, 10040):
                    continue
                self.log(1, "PCLink: ethernet: %s" % exc)
                return DRIVER_EIO
            if got is None or not self._wanted(got):
                continue
            if not self.peer_logged:
                self.log(1, "PCLink: a C64 is talking on ethernet network %d" % self.network)
                self.peer_logged = True
            self.take(got[0], got[2])
            if self.ip >= self.il:
                continue  # empty
            b = self.ibuf[self.ip]
            self.ip += 1
            return b

    def getb(self, use_timeout):
        if self.errno != DRIVER_SUCCESS:
            return EOF
        if self.ip >= self.il:
            return EOF
        b = self.ibuf[self.ip]
        self.ip += 1
        return b

    def getbytes(self, n):
        if self.ip + n > self.il:
            out = self.ibuf[self.ip:self.il]
            self.ip = self.il
            if self.errno == DRIVER_SUCCESS:
                self.errno = DRIVER_EIO
            return bytes(out) + bytes(n - len(out))
        out = self.ibuf[self.ip:self.ip + n]
        self.ip += n
        return bytes(out)

    # --- output -----------------------------------------------------------------

    def sendb(self, b):
        if len(self.obuf) >= BUF_SIZE:
            if self.errno == DRIVER_SUCCESS:
                self.errno = DRIVER_EIO
            return
        self.obuf.append(b & 0xff)

    def sendbytes(self, data):
        room = BUF_SIZE - len(self.obuf)
        if len(data) > room:
            self.obuf += data[:room]
            if self.errno == DRIVER_SUCCESS:
                self.errno = DRIVER_EIO
            return
        self.obuf += data

    def flush(self):
        if self.obuf and self.errno == DRIVER_SUCCESS:
            data, self.obuf = bytes(self.obuf), bytearray()
            try:
                self.sock.sendto(data, self.reply_to)
            except OSError as exc:
                self.log(1, "PCLink: couldn't send to the C64: %s" % exc)
                return DRIVER_EIO
        return self.errno

    def done(self):
        return self.errno

    def clean(self):
        self.ibuf, self.ip, self.il = b"", 0, 0
        self.obuf = bytearray()
        return False

    def shutdown(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None
        self.inited = False
