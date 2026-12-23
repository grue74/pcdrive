# SPDX-License-Identifier: GPL-2.0-or-later
"""The C64 side of a PCLink link, for tests: plays IDEDOS behind an FT245 FIFO.

A PCLink server (ideservd -m vice, or pclink.py) connects to us as a TCP
client. We send request frames the way IDEDOS does and read the replies by
their known shape, so a reply is complete without waiting for a timeout:

    normal set   N open, G read sectors, S/P write sectors, D close, I status
    compat set   O open, R read bytes, W write bytes, C close

A command byte with bit 7 set (0xCE, 0xC7, ...) asks for CRC-8 framing. Like
IDEDOS, the next request goes out only after the whole reply is in, and sector
or byte data goes out only after the server has acknowledged the header.
"""

import socket
import time

from pclink import crc8

SECTOR = 512


class LinkError(Exception):
    pass


class C64Link:
    """One accepted connection from a PCLink server."""

    def __init__(self, sock, timeout=5.0):
        self.sock = sock
        self.timeout = timeout
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    # --- raw I/O -----------------------------------------------------------------

    def send(self, data):
        self.sock.sendall(bytes(data))

    def recv_exact(self, n, got=b""):
        buf = bytearray()
        deadline = time.monotonic() + self.timeout
        while len(buf) < n:
            left = deadline - time.monotonic()
            if left <= 0:
                raise LinkError("timeout: wanted %d bytes, got %r after %r" % (n, bytes(buf), got))
            self.sock.settimeout(left)
            try:
                chunk = self.sock.recv(n - len(buf))
            except socket.timeout:
                continue
            if not chunk:
                raise LinkError("connection closed: wanted %d bytes, got %r" % (n, bytes(buf)))
            buf += chunk
        return bytes(buf)

    def quiet(self, wait):
        """Whatever arrives within wait seconds (normally nothing)."""
        buf = bytearray()
        deadline = time.monotonic() + wait
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return bytes(buf)
            self.sock.settimeout(left)
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout:
                return bytes(buf)
            except OSError:
                return bytes(buf)
            if not chunk:
                return bytes(buf)
            buf += chunk

    # --- framing -------------------------------------------------------------------

    @staticmethod
    def frame(cmd, body, crc, end):
        """cmd byte + body, then (CRC) and the frame byte; cmd | 0x80 when crc."""
        if crc:
            cmd |= 0x80
            return bytes((cmd,)) + body + bytes((crc8(body, first=cmd), end))
        return bytes((cmd,)) + body + bytes((end,))

    def _trailer(self, crc):
        return self.recv_exact(2 if crc else 1)

    # --- normal command set ----------------------------------------------------------

    def status(self, cmd=b"", crc=False, channel=0x0f):
        """I: runs a command-channel command and returns the error channel."""
        self.send(self.frame(0x49, bytes((channel,)) + cmd + b"\0", crc, 0x5a))
        n = self.recv_exact(1)
        return n + self.recv_exact(n[0]) + self._trailer(crc)

    def open(self, channel, name, crc=False):
        """N: returns the 6-byte reply (status | 0x80, mode, length) and the trailer."""
        self.send(self.frame(0x4e, bytes((channel,)) + name + b"\0", crc, 0x5a))
        return self.recv_exact(6) + self._trailer(crc)

    def read(self, channel, address, sectors, crc=False):
        """G: reads sectors; stops after a sector whose status is an error."""
        body = bytes((channel,)) + address.to_bytes(3, "little") + bytes((sectors,))
        self.send(self.frame(0x47, body, crc, 0x5a))
        out = self.recv_exact(1)
        out += self._trailer(crc)
        if out[0] != 0x80:
            return out
        for _ in range(sectors):
            part = self.recv_exact(SECTOR + 1)
            out += part + self._trailer(crc)
            if part[-1] != 0x80:
                break
        return out

    def write(self, channel, address, data, crc=False, pad=False):
        """S (P with pad): writes whole sectors; data is zero-padded to 512 bytes."""
        sectors = max(1, -(-len(data) // SECTOR))
        data = data + bytes(sectors * SECTOR - len(data))
        body = bytes((channel,)) + address.to_bytes(3, "little") + bytes((sectors,))
        cmd = 0x50 if pad and not crc else 0x53
        self.send(self.frame(cmd, body, crc, 0x5a))
        out = self.recv_exact(1) + self._trailer(crc)
        if out[0] != 0x80:
            return out
        blob = bytearray()
        for i in range(sectors):
            sector = data[i * SECTOR:(i + 1) * SECTOR]
            if crc:
                blob += sector + bytes((crc8(sector), 0x5a))
            elif pad:
                blob += sector + b"\0\x5a"
            else:
                blob += sector + b"\x5a"
        self.send(blob)
        return out + self.recv_exact(1) + self._trailer(crc)

    def close_channel(self, channel, length=0, crc=False):
        """D: closes; length is the exact file length after writing."""
        body = bytes((channel,)) + length.to_bytes(4, "little")
        self.send(self.frame(0x44, body, crc, 0x5a))
        return self.recv_exact(1) + self._trailer(crc)

    # --- compat command set ------------------------------------------------------------

    def copen(self, channel, name, crc=False):
        """O: returns one status byte (0 read, 2 status, 4 write, 6 error)."""
        body = bytes((channel,)) + name + b"\0"
        if crc:
            self.send(bytes((0xcf,)) + body + bytes((crc8(body, first=0xcf), 0)))
        else:
            self.send(bytes((0x4f,)) + body)
        return self.recv_exact(1)

    def cread(self, channel, n, crc=False):
        """R: asks for n bytes; the reply is 0, ~count (2 bytes), data, (CRC), status."""
        body = bytes((channel, n & 0xff, (n >> 8) & 0xff))
        self.send(self.frame(0x52, body, crc, 0x00))
        out = self.recv_exact(1) + self.recv_exact(2)
        if out[1:3] == b"\0\0":  # the error form: no data
            return out + self.recv_exact(2 if crc else 1)
        count = ~(out[1] | out[2] << 8) & 0xffff
        return out + self.recv_exact(count + (2 if crc else 1))

    def cwrite(self, channel, data, crc=False):
        """W: sends data once the server has answered 0."""
        n = len(data)
        body = bytes((channel, n & 0xff, (n >> 8) & 0xff))
        self.send(self.frame(0x57, body, crc, 0x00))
        out = self.recv_exact(1)
        if out != b"\0":
            return out
        if crc:
            self.send(data + bytes((crc8(data), 0)))
        else:
            self.send(data + b"\0")
        return out + self.recv_exact(1)

    def cclose(self, channel, crc=False):
        """C: returns one byte."""
        self.send(self.frame(0x43, bytes((channel,)), crc, 0x00))
        return self.recv_exact(1)

    # --- whole operations ----------------------------------------------------------------

    def load(self, channel, name, crc=False):
        """Opens, reads all sectors, closes (normal set). Returns all reply bytes."""
        out = self.open(channel, name, crc)
        if out[0] != 0x80:
            return out
        length = int.from_bytes(out[2:6], "little")
        sectors = max(1, -(-length // SECTOR))
        address = 0
        while sectors:
            n = min(sectors, 128)
            out += self.read(channel, address, n, crc)
            address += n * 2
            sectors -= n
        return out + self.close_channel(channel, 0, crc)

    def save(self, channel, name, data, crc=False, pad=False):
        """Opens for writing, writes the sectors, closes with the exact length."""
        out = self.open(channel, name, crc)
        if out[0] != 0x80:
            return out
        address = 0
        rest = data
        while rest:
            chunk = rest[:128 * SECTOR]
            out += self.write(channel, address, chunk, crc, pad)
            address += 2 * (-(-len(chunk) // SECTOR))
            rest = rest[len(chunk):]
        return out + self.close_channel(channel, len(data), crc)

    def cload(self, channel, name, chunk=254, crc=False, limit=400):
        """Opens, reads chunks until end of file (status 0x40/0x42), closes (compat set)."""
        out = self.copen(channel, name, crc)
        if out != b"\0":
            return out
        for _ in range(limit):
            part = self.cread(channel, chunk, crc)
            out += part
            if part[-1] & 0x40 or part[1:3] == b"\0\0":
                break
        return out + self.cclose(channel, crc)

    def csave(self, channel, name, data, chunk=254, crc=False):
        out = self.copen(channel, name, crc)
        if out != b"\x04":
            return out
        for i in range(0, len(data), chunk):
            out += self.cwrite(channel, data[i:i + chunk], crc)
        return out + self.cclose(channel, crc)
