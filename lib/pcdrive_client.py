#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""PC Drive protocol client, for tests, scripts and benchmarks.

    pcdrive_client.py HOST ls [PATH]
    pcdrive_client.py HOST get REMOTE [LOCAL]
    pcdrive_client.py HOST put LOCAL REMOTE
    pcdrive_client.py HOST bench REMOTE         read a file in 512-byte and 64 KB requests
    pcdrive_client.py --discover                list the servers that answer on the LAN

It sends the same requests as the Ultimate's firmware (see PROTOCOL.md).
"""

import argparse
import os
import socket
import struct
import sys
import time

from pcdrive_server import (  # noqa: F401 (constants re-exported for tests)
    HEADER, MAX_IO, DEFAULT_PORT,
    OP_HELLO, OP_STAT, OP_LIST, OP_OPEN, OP_READ, OP_WRITE, OP_CLOSE, OP_TRUNCATE,
    OP_MKDIR, OP_DELETE, OP_RENAME, OP_FSINFO, OP_PING, OP_SETATTR,
    M_READ, M_WRITE, M_CREATE, M_TRUNCATE, M_EXCLUSIVE, T_DIR, ST_OK,
    PCDriveError, p_str, Reader)


class Entry:
    def __init__(self, r):
        self.type, self.attr, self.size, self.mtime = r.u8(), r.u8(), r.u64(), r.u32()
        self.name = r.str()

    @property
    def is_dir(self):
        return self.type == T_DIR

    def __repr__(self):
        return "<%s %r %d>" % ("dir" if self.is_dir else "file", self.name, self.size)


class Client:
    def __init__(self, host, port=DEFAULT_PORT, password="", charset="cp437", max_name=120,
                 timeout=10.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.tag = 0
        self.charset = charset
        r = self.call(OP_HELLO, struct.pack("<HH", 1, max_name) + p_str(charset.encode())
                      + p_str(b"pcdrive_client.py") + p_str(password.encode("utf-8")))
        self.version, self.caps, self.max_io = r.u16(), r.u32(), r.u32()
        self.server_name = r.str().decode("utf-8", "replace")

    def close(self):
        self.sock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _recv(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("server closed the connection")
            buf += chunk
        return bytes(buf)

    def raw(self, op, payload=b""):
        """Sends one request; returns (status, payload)."""
        self.tag = (self.tag + 1) & 0xFFFF
        self.sock.sendall(HEADER.pack(len(payload), op, 0, self.tag) + payload)
        length, rop, status, tag = HEADER.unpack(self._recv(HEADER.size))
        data = self._recv(length) if length else b""
        if rop != op or tag != self.tag:
            raise ConnectionError("response out of step (op %02x tag %d)" % (rop, tag))
        return status, data

    def call(self, op, payload=b""):
        status, data = self.raw(op, payload)
        if status != ST_OK:
            raise PCDriveError(status, data.decode("utf-8", "replace"))
        return Reader(data)

    def enc(self, path):
        return path if isinstance(path, bytes) else path.encode(self.charset)

    # --- operations ---------------------------------------------------------

    def stat(self, path):
        return Entry(self.call(OP_STAT, p_str(self.enc(path))))

    def list(self, path=""):
        entries = []
        while True:
            r = self.call(OP_LIST, p_str(self.enc(path)) + struct.pack("<I", len(entries)))
            more, count = r.u8(), r.u16()
            entries += [Entry(r) for _ in range(count)]
            if not more:
                return entries

    def open(self, path, mode=M_READ):
        r = self.call(OP_OPEN, p_str(self.enc(path)) + bytes([mode]))
        handle = r.u32()
        return handle, Entry(r)

    def read(self, handle, offset, length):
        return bytes(self.call(OP_READ, struct.pack("<IQI", handle, offset, length)).rest())

    def write(self, handle, offset, data):
        return self.call(OP_WRITE, struct.pack("<IQ", handle, offset) + data).u32()

    def close_handle(self, handle):
        self.call(OP_CLOSE, struct.pack("<I", handle))

    def truncate(self, handle, size):
        self.call(OP_TRUNCATE, struct.pack("<IQ", handle, size))

    def mkdir(self, path):
        self.call(OP_MKDIR, p_str(self.enc(path)))

    def delete(self, path):
        self.call(OP_DELETE, p_str(self.enc(path)))

    def rename(self, src, dst):
        self.call(OP_RENAME, p_str(self.enc(src)) + p_str(self.enc(dst)))

    def fsinfo(self, path=""):
        r = self.call(OP_FSINFO, p_str(self.enc(path)))
        return r.u64(), r.u64()

    def setattr(self, path, attr, mask):
        self.call(OP_SETATTR, p_str(self.enc(path)) + bytes([attr, mask]))

    def ping(self, data=b""):
        return bytes(self.call(OP_PING, data).rest())

    # --- whole files --------------------------------------------------------

    def get(self, path, chunk=None):
        chunk = chunk or self.max_io
        handle, entry = self.open(path, M_READ)
        try:
            parts, offset = [], 0
            while True:
                data = self.read(handle, offset, chunk)
                if not data:
                    break
                parts.append(data)
                offset += len(data)
            return b"".join(parts)
        finally:
            self.close_handle(handle)

    def put(self, path, data):
        handle, _ = self.open(path, M_WRITE | M_CREATE | M_TRUNCATE)
        try:
            for offset in range(0, len(data), self.max_io):
                self.write(handle, offset, data[offset:offset + self.max_io])
        finally:
            self.close_handle(handle)


def discover(port=DEFAULT_PORT, wait=1.0):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(wait)
    sock.sendto(b"PCDRIVE?", ("255.255.255.255", port))
    found = []
    end = time.time() + wait
    while time.time() < end:
        try:
            data, addr = sock.recvfrom(256)
        except socket.timeout:
            break
        found.append((addr[0], data.decode("utf-8", "replace")))
    return found


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("host", nargs="?")
    ap.add_argument("cmd", nargs="?", default="ls", choices=["ls", "get", "put", "bench"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("-p", "--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--password", default=os.environ.get("PCDRIVE_PASSWORD", ""))
    ap.add_argument("--discover", action="store_true")
    a = ap.parse_args(argv)
    if a.discover:
        for ip, text in discover(a.port):
            print(ip, text)
        return 0
    if not a.host:
        ap.error("host required")
    with Client(a.host, a.port, a.password) as c:
        if a.cmd == "ls":
            for e in c.list(a.args[0] if a.args else ""):
                print("%-5s %10d %s" % ("<DIR>" if e.is_dir else "", e.size,
                                        e.name.decode(c.charset)))
        elif a.cmd == "get":
            data = c.get(a.args[0])
            out = a.args[1] if len(a.args) > 1 else os.path.basename(a.args[0])
            with open(out, "wb") as f:
                f.write(data)
            print("%d bytes" % len(data))
        elif a.cmd == "put":
            with open(a.args[0], "rb") as f:
                c.put(a.args[1], f.read())
        elif a.cmd == "bench":
            for chunk in (512, 4096, c.max_io):
                t0 = time.perf_counter()
                n = len(c.get(a.args[0], chunk))
                dt = time.perf_counter() - t0
                print("%6d-byte reads: %d bytes in %.3f s, %.1f KB/s" % (chunk, n, dt, n / dt / 1024))
    return 0


if __name__ == "__main__":
    sys.exit(main())
