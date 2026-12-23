#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""PC Drive server: share folders on this computer with an Ultimate over the LAN.

The Ultimate (1541 Ultimate-II+, Ultimate 64, ...) shows each configured PC
Drive server under /pc in its file browser and uses the shared folders much
like a USB stick: browse, run, mount images, copy, and read or write parts of
big images in place.

    pcdrive_server.py E:\\C64                 share one folder (read-only)
    pcdrive_server.py -w ~/c64                share one folder, writable
    pcdrive_server.py --write work games=~/c64/games work=~/c64/work
                                              two shares, only work writable
    pcdrive_server.py games=E:\\Games work=D:\\Work
                                              share several; the root lists them

Runs on Windows, Linux and macOS with Python 3.8 or newer; it needs nothing
outside the standard library. The protocol is described in
PROTOCOL.md.
"""

import argparse
import codecs
import errno
import hmac
import json
import os
import shutil
import socket
import socketserver
import stat as stat_mod
import struct
import sys
import threading
import time

PROTOCOL_VERSION = 1
DEFAULT_PORT = 6510
MAX_IO = 65536
MAX_PAYLOAD = MAX_IO + 64
MAX_HANDLES = 64
HEADER = struct.Struct("<IBBH")

# Operations
OP_HELLO = 0x01
OP_STAT = 0x02
OP_LIST = 0x03
OP_OPEN = 0x04
OP_READ = 0x05
OP_WRITE = 0x06
OP_CLOSE = 0x07
OP_TRUNCATE = 0x08
OP_MKDIR = 0x09
OP_DELETE = 0x0A
OP_RENAME = 0x0B
OP_FSINFO = 0x0C
OP_PING = 0x0D
OP_SETATTR = 0x0E

# Status codes
ST_OK = 0
ST_NOT_FOUND = 1
ST_NO_PATH = 2
ST_EXISTS = 3
ST_DENIED = 4
ST_READ_ONLY = 5
ST_INVALID = 6
ST_IO = 7
ST_BAD_HANDLE = 8
ST_NOT_EMPTY = 9
ST_NO_SPACE = 10
ST_AUTH = 11
ST_UNSUPPORTED = 12
ST_IS_DIR = 13
ST_NOT_DIR = 14
ST_TOO_MANY = 15
ST_PROTOCOL = 16

# OPEN mode bits
M_READ = 0x01
M_WRITE = 0x02
M_CREATE = 0x04
M_TRUNCATE = 0x08
M_EXCLUSIVE = 0x10

# HELLO capability bits
CAP_WRITABLE = 0x01
CAP_SHARE_LIST = 0x02

# Entry types and attributes
T_FILE = 0
T_DIR = 1
A_READ_ONLY = 0x01
A_HIDDEN = 0x02

WINDOWS = os.name == "nt"
WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
WINDOWS_RESERVED.update("COM%d" % i for i in range(1, 10))
WINDOWS_RESERVED.update("LPT%d" % i for i in range(1, 10))

ERRNO_STATUS = {
    errno.ENOENT: ST_NOT_FOUND,
    errno.EEXIST: ST_EXISTS,
    errno.EACCES: ST_DENIED,
    errno.EPERM: ST_DENIED,
    errno.ENOTEMPTY: ST_NOT_EMPTY,
    errno.ENOSPC: ST_NO_SPACE,
    errno.EISDIR: ST_IS_DIR,
    errno.ENOTDIR: ST_NOT_DIR,
    errno.EROFS: ST_READ_ONLY,
    errno.ENAMETOOLONG: ST_INVALID,
    errno.EINVAL: ST_INVALID,
}


class PCDriveError(Exception):
    """An operation failed; status is the protocol status code to send."""

    def __init__(self, status, message=""):
        super().__init__(message or "status %d" % status)
        self.status = status
        self.message = message


# --- FAT-style attributes: hostattrs.py ---------------------------------------

from hostattrs import (MACOS, SIDECAR, WIN_HIDDEN, WIN_READONLY,  # noqa: E402,F401
                       host_attrs, set_host_attrs, sidecar_flag, sidecar_load, sidecar_move)


def error_from_os(exc):
    status = ERRNO_STATUS.get(exc.errno, ST_IO)
    return PCDriveError(status, exc.strerror or str(exc))


# --------------------------------------------------------------------------
# Payload encoding helpers
# --------------------------------------------------------------------------

class Reader:
    """Reads the fields of a request payload in order."""

    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, n):
        if self.pos + n > len(self.data):
            raise PCDriveError(ST_PROTOCOL, "payload too short")
        chunk = self.data[self.pos:self.pos + n]
        self.pos += n
        return chunk

    def u8(self):
        return self.take(1)[0]

    def u16(self):
        return struct.unpack("<H", self.take(2))[0]

    def u32(self):
        return struct.unpack("<I", self.take(4))[0]

    def u64(self):
        return struct.unpack("<Q", self.take(8))[0]

    def str(self):
        return bytes(self.take(self.u16()))

    def rest(self):
        chunk = self.data[self.pos:]
        self.pos = len(self.data)
        return chunk


def p_str(b):
    return struct.pack("<H", len(b)) + b


# --------------------------------------------------------------------------
# Shares and name mapping
# --------------------------------------------------------------------------

class Share:
    def __init__(self, name, path, writable=None):
        self.name = name
        self.root = os.path.realpath(os.path.expanduser(path))
        self.writable = writable  # None: as --writable says for all shares
        if not os.path.isdir(self.root):
            raise SystemExit("not a folder: %s" % path)


class Entry:
    """One resolved object: its host path, wire name and stat result."""

    __slots__ = ("host_path", "wire", "st", "share", "virtual")

    def __init__(self, host_path, wire, st, share, virtual=False):
        self.host_path = host_path
        self.wire = wire
        self.st = st
        self.share = share
        self.virtual = virtual  # the share-list root, or a share's own folder in that list

    @property
    def is_dir(self):
        return stat_mod.S_ISDIR(self.st.st_mode)


class Session:
    """The state of one client connection."""

    def __init__(self, server):
        self.server = server
        self.config = server.config
        self.charset = "cp437"
        self.max_name = 120
        self.hello_done = False
        self.handles = {}
        self.traffic = {}       # handle -> [bytes read, bytes written], for the log
        self.peer = "?"
        self.next_handle = 1

    # --- names -------------------------------------------------------------

    def wire_name(self, host_name):
        """Maps a host name to the name the client sees."""
        out = bytearray()
        for ch in host_name:
            if ord(ch) < 32 or ch in "/\\":
                out += b"_"
                continue
            try:
                out += ch.encode(self.charset)
            except UnicodeEncodeError:
                out += b"_"
        return bytes(out[:self.max_name])

    def host_name(self, wire):
        """Turns a new name from the client into a host name, or refuses it."""
        try:
            name = wire.decode(self.charset)
        except UnicodeDecodeError:
            raise PCDriveError(ST_INVALID, "name not in %s" % self.charset)
        if name in ("", ".", "..") or name.lower().startswith(SIDECAR):
            raise PCDriveError(ST_INVALID, "invalid name")
        if any(ord(c) < 32 or c in "/\\:" for c in name):
            raise PCDriveError(ST_INVALID, "invalid character in name")
        if WINDOWS:
            if any(c in '<>"|?*' for c in name) or name[-1] in ". ":
                raise PCDriveError(ST_INVALID, "name not allowed on Windows")
            if name.split(".")[0].upper().rstrip() in WINDOWS_RESERVED:
                raise PCDriveError(ST_INVALID, "reserved name on Windows")
        return name

    # --- containment -------------------------------------------------------

    def inside(self, share, host_path):
        """True when the real location of host_path lies inside the share."""
        if self.config.follow_links:
            return True
        real = os.path.realpath(host_path)
        try:
            return os.path.commonpath([real, share.root]) == share.root
        except ValueError:  # different drives on Windows
            return False

    # --- activity log ------------------------------------------------------

    def activity(self, text):
        """What a user watches: files opened, closed, made, deleted, renamed."""
        self.server.log(1, "%s %s" % (self.peer, text))

    def shown(self, host_path):
        """A host path as share/relative path, the way the client names it."""
        for share in self.config.shares:
            if self.inside(share, host_path):
                rel = os.path.relpath(host_path, share.root)
                rel = "" if rel == "." else rel.replace(os.sep, "/")
                return share.name + ("/" + rel if rel else "")
        return host_path

    # --- listing and lookup ------------------------------------------------

    def scan(self, parent):
        """Lists a real folder: [(wire, host_name, host_path, stat)], first wire name wins."""
        result = []
        seen = set()
        try:
            names = sorted(os.listdir(parent.host_path), key=lambda s: (s.lower(), s))
        except OSError as exc:
            raise error_from_os(exc)
        for name in names:
            if name == SIDECAR or name == SIDECAR + ".tmp":
                continue
            path = os.path.join(parent.host_path, name)
            try:
                st = os.stat(path)
            except OSError:
                continue  # broken link, or it vanished
            if os.path.islink(path) and not self.inside(parent.share, path):
                continue
            wire = self.wire_name(name)
            if not wire or wire in seen:
                continue
            seen.add(wire)
            result.append((wire, name, path, st))
        return result

    def root_entry(self):
        shares = self.config.shares
        if len(shares) == 1:
            share = shares[0]
            return Entry(share.root, b"", os.stat(share.root), share)
        return Entry("", b"", os.stat(shares[0].root), None, virtual=True)

    def child(self, parent, wire):
        """Finds the entry called wire in folder parent, or None."""
        if parent.share is None:  # the share list
            for share in self.config.shares:
                if self.wire_name(share.name) == wire:
                    return Entry(share.root, wire, os.stat(share.root), share, virtual=True)
            for share in self.config.shares:
                if self.wire_name(share.name).lower() == wire.lower():
                    return Entry(share.root, self.wire_name(share.name), os.stat(share.root),
                                 share, virtual=True)
            return None
        # Fast path, no listing: the name decodes to a host name that exists and maps
        # back to the same wire name. On a case-insensitive host (Windows, macOS) the
        # OS also finds other spellings; that is rule 2 of the lookup anyway.
        try:
            name = wire.decode(self.charset)
            fast = name not in (".", "..", SIDECAR) and not any(c in "/\\:" for c in name)
            if fast and WINDOWS:
                # Win32 drops trailing dots and spaces and knows device names (CON, NUL)
                fast = name[-1] not in ". " and \
                    name.split(".")[0].upper().rstrip() not in WINDOWS_RESERVED
            if fast:
                path = os.path.join(parent.host_path, name)
                if self.wire_name(name) == wire and os.path.exists(path) \
                        and self.inside(parent.share, path):
                    return Entry(path, wire, os.stat(path), parent.share)
        except (UnicodeDecodeError, OSError, ValueError):
            pass
        entries = self.scan(parent)
        for w, name, path, st in entries:
            if w == wire:
                return Entry(path, w, st, parent.share)
        lower = wire.lower()
        for w, name, path, st in entries:
            if w.lower() == lower:
                return Entry(path, w, st, parent.share)
        return None

    def split(self, path):
        if path in (b"", b"/"):
            return []
        parts = path.strip(b"/").split(b"/")
        for part in parts:
            if part in (b"", b".", b".."):
                raise PCDriveError(ST_INVALID, "invalid path")
        return parts

    def resolve(self, path):
        """Resolves a whole path to an Entry, or raises NOT_FOUND / NO_PATH."""
        parts = self.split(path)
        entry = self.root_entry()
        for i, part in enumerate(parts):
            if not (entry.virtual and entry.share is None) and not entry.is_dir:
                raise PCDriveError(ST_NO_PATH, "not a folder")
            found = self.child(entry, part)
            if found is None:
                raise PCDriveError(ST_NOT_FOUND if i == len(parts) - 1 else ST_NO_PATH,
                                   "not found")
            entry = found
        return entry

    def resolve_parent(self, path):
        """Resolves all but the last component; returns (parent Entry, last wire name)."""
        parts = self.split(path)
        if not parts:
            raise PCDriveError(ST_DENIED, "the root")
        if len(parts) > 1:
            try:
                parent = self.resolve(b"/".join(parts[:-1]))
            except PCDriveError as exc:
                if exc.status == ST_NOT_FOUND:
                    raise PCDriveError(ST_NO_PATH, "folder not found")
                raise
        else:
            parent = self.root_entry()
        if parent.share is None:
            raise PCDriveError(ST_DENIED, "the share list is fixed")
        if not parent.is_dir:
            raise PCDriveError(ST_NO_PATH, "not a folder")
        return parent, parts[-1]

    def entry_bytes(self, wire, st, host_path=None, sidecar=None, share=None):
        """share: the share the entry is in, or None for the share list."""
        is_dir = stat_mod.S_ISDIR(st.st_mode)
        attr = 0
        read_only, hidden = host_attrs(host_path, st, sidecar) if host_path else (False, False)
        if not self.writable(share) or read_only:
            attr |= A_READ_ONLY
        if hidden:
            attr |= A_HIDDEN
        size = 0 if is_dir else st.st_size
        mtime = max(0, min(int(st.st_mtime), 0xFFFFFFFF))
        return struct.pack("<BBQI", T_DIR if is_dir else T_FILE, attr, size, mtime) + p_str(wire)

    def writable(self, share):
        """Whether the machine may write in share; None, the share list, counts as
        writable when any share is, which is what HELLO tells the Ultimate."""
        if share is None:
            return any(self.writable(s) for s in self.config.shares)
        return bool(self.config.writable if share.writable is None else share.writable)

    def require_writable(self, share):
        if not self.writable(share):
            raise PCDriveError(ST_READ_ONLY, "share is read-only")

    # --- operations --------------------------------------------------------

    def op_hello(self, r):
        version = r.u16()
        max_name = r.u16()
        charset = r.str().decode("ascii", "replace")
        client = r.str().decode("utf-8", "replace")
        password = r.str()
        if version < 1:
            raise PCDriveError(ST_UNSUPPORTED, "protocol version")
        try:
            codecs.lookup(charset)
        except LookupError:
            raise PCDriveError(ST_UNSUPPORTED, "unknown charset %s" % charset)
        expected = self.config.password.encode("utf-8")
        if not hmac.compare_digest(password, expected):
            raise PCDriveError(ST_AUTH, "wrong password")
        self.charset = charset
        self.max_name = max(12, min(max_name, 255))
        self.hello_done = True
        self.server.log(1, "HELLO from %s (charset %s, names up to %d)" % (client, charset, self.max_name))
        caps = 0
        if self.writable(None):  # any share: the read-only ones flag their entries
            caps |= CAP_WRITABLE
        if len(self.config.shares) > 1:
            caps |= CAP_SHARE_LIST
        name = self.config.name.encode("utf-8")
        return struct.pack("<HII", PROTOCOL_VERSION, caps, MAX_IO) + p_str(name)

    def op_stat(self, r):
        entry = self.resolve(r.str())
        return self.entry_bytes(entry.wire, entry.st, entry.host_path or None, share=entry.share)

    def op_list(self, r):
        folder = self.resolve(r.str())
        start = r.u32()
        if folder.share is None:
            sidecar = {}
            items = [(self.wire_name(s.name), os.stat(s.root), None, s)
                     for s in self.config.shares]
        else:
            if not folder.is_dir:
                raise PCDriveError(ST_NOT_DIR, "not a folder")
            sidecar = sidecar_load(folder.host_path)
            items = [(w, st, path, folder.share) for w, name, path, st in self.scan(folder)]
        out = []
        size = 3
        count = 0
        index = start
        while index < len(items):
            wire, st, host_path, share = items[index]
            blob = self.entry_bytes(wire, st, host_path, sidecar, share)
            if size + len(blob) > MAX_IO:
                break
            out.append(blob)
            size += len(blob)
            count += 1
            index += 1
        more = 1 if index < len(items) else 0
        return struct.pack("<BH", more, count) + b"".join(out)

    def op_open(self, r):
        path = r.str()
        mode = r.u8()
        if not mode & (M_READ | M_WRITE):
            raise PCDriveError(ST_INVALID, "mode without read or write")
        writing = bool(mode & (M_WRITE | M_CREATE | M_TRUNCATE))
        if writing and not self.writable(None):
            self.require_writable(None)  # nothing is writable: say so before looking
        if len(self.handles) >= MAX_HANDLES:
            raise PCDriveError(ST_TOO_MANY, "too many open files")
        if mode & M_CREATE:
            parent, last = self.resolve_parent(path)
            entry = self.child(parent, last)
            if entry is not None and mode & M_EXCLUSIVE:
                raise PCDriveError(ST_EXISTS, "exists")
            if entry is None:
                host_path = os.path.join(parent.host_path, self.host_name(last))
                if not self.inside(parent.share, os.path.dirname(host_path)):
                    raise PCDriveError(ST_DENIED, "outside the share")
            else:
                host_path = entry.host_path
            share = parent.share
        else:
            entry = self.resolve(path)
            host_path = entry.host_path
            share = entry.share
        if writing:
            self.require_writable(share)
        if entry is not None and entry.is_dir:
            raise PCDriveError(ST_IS_DIR, "is a folder")
        if mode & M_WRITE:
            flags = os.O_RDWR if mode & M_READ else os.O_WRONLY
        else:
            flags = os.O_RDONLY
        if mode & M_CREATE:
            flags |= os.O_CREAT
            if mode & M_EXCLUSIVE:
                flags |= os.O_EXCL
        if mode & M_TRUNCATE:
            flags |= os.O_TRUNC
        flags |= getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(host_path, flags, 0o666)
        except OSError as exc:
            raise error_from_os(exc)
        handle = self.next_handle
        self.next_handle = (self.next_handle % 0xFFFFFFFE) + 1
        self.handles[handle] = (fd, host_path, share)
        self.traffic[handle] = [0, 0, time.perf_counter()]  # read, written, opened at
        st = os.fstat(fd)
        name = os.path.basename(host_path)
        how = "created" if (mode & M_CREATE) and entry is None else (
            "opened for writing" if mode & M_WRITE else "opened")
        self.activity("%s %s" % (how, self.shown(host_path)))
        return struct.pack("<I", handle) + self.entry_bytes(self.wire_name(name), st, host_path,
                                                            share=share)

    def handle(self, r):
        h = r.u32()
        if h not in self.handles:
            raise PCDriveError(ST_BAD_HANDLE, "bad handle")
        return h, self.handles[h][0]

    def op_read(self, r):
        h, fd = self.handle(r)
        offset = r.u64()
        length = r.u32()
        if length > MAX_IO:
            raise PCDriveError(ST_INVALID, "read too long")
        try:
            os.lseek(fd, offset, os.SEEK_SET)
            chunks = []
            remaining = length
            while remaining:
                chunk = os.read(fd, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            self.traffic[h][0] += length - remaining
            return b"".join(chunks)
        except OSError as exc:
            raise error_from_os(exc)

    def op_write(self, r):
        h, fd = self.handle(r)
        self.require_writable(self.handles[h][2])
        offset = r.u64()
        data = r.rest()
        if len(data) > MAX_IO:
            raise PCDriveError(ST_INVALID, "write too long")
        try:
            os.lseek(fd, offset, os.SEEK_SET)
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
        except OSError as exc:
            raise error_from_os(exc)
        self.traffic[h][1] += len(data)
        return struct.pack("<I", len(data))

    def op_close(self, r):
        h, fd = self.handle(r)
        host_path = self.handles.pop(h)[1]
        nread, nwritten, opened = self.traffic.pop(h, (0, 0, time.perf_counter()))
        seconds = time.perf_counter() - opened
        try:
            os.close(fd)
        except OSError as exc:
            raise error_from_os(exc)
        done = []
        if nread:
            done.append("read %s" % human_size(nread))
        if nwritten:
            done.append("wrote %s" % human_size(nwritten))
        if done:
            # how long since the open, and the speed (no speed under 10 ms)
            done[-1] += " in %.2f s" % seconds
            if seconds >= 0.01:
                done[-1] += ", %.1f KB/s" % ((nread + nwritten) / seconds / 1024.0)
        self.activity("closed %s%s" % (self.shown(host_path),
                                       (": " + ", ".join(done)) if done else ""))
        return b""

    def op_truncate(self, r):
        h, fd = self.handle(r)
        self.require_writable(self.handles[h][2])
        size = r.u64()
        try:
            os.ftruncate(fd, size)
        except OSError as exc:
            raise error_from_os(exc)
        return b""

    def op_mkdir(self, r):
        self.require_writable(None)
        parent, last = self.resolve_parent(r.str())
        self.require_writable(parent.share)
        if self.child(parent, last) is not None:
            raise PCDriveError(ST_EXISTS, "exists")
        path = os.path.join(parent.host_path, self.host_name(last))
        try:
            os.mkdir(path)
        except OSError as exc:
            raise error_from_os(exc)
        self.activity("made folder %s" % self.shown(path))
        return b""

    def op_delete(self, r):
        self.require_writable(None)
        entry = self.resolve(r.str())
        if entry.virtual or entry.host_path == entry.share.root:
            raise PCDriveError(ST_DENIED, "cannot delete a share")
        self.require_writable(entry.share)
        if host_attrs(entry.host_path, entry.st)[0]:
            raise PCDriveError(ST_DENIED, "read-only")
        try:
            if entry.is_dir and not os.path.islink(entry.host_path):
                os.rmdir(entry.host_path)
            else:
                os.remove(entry.host_path)
        except OSError as exc:
            if entry.is_dir and exc.errno in (errno.EEXIST, errno.ENOTEMPTY, 145):
                raise PCDriveError(ST_NOT_EMPTY, "folder not empty")
            raise error_from_os(exc)
        sidecar_move(os.path.dirname(entry.host_path), os.path.basename(entry.host_path), None, None)
        self.activity("deleted %s%s" % ("folder " if entry.is_dir else "", self.shown(entry.host_path)))
        return b""

    def op_rename(self, r):
        self.require_writable(None)
        src = self.resolve(r.str())
        if src.virtual or src.host_path == src.share.root:
            raise PCDriveError(ST_DENIED, "cannot rename a share")
        self.require_writable(src.share)
        parent, last = self.resolve_parent(r.str())
        if parent.share is not src.share:
            raise PCDriveError(ST_DENIED, "cannot move between shares")
        target = self.child(parent, last)
        if target is not None and os.path.normcase(target.host_path) != os.path.normcase(src.host_path):
            raise PCDriveError(ST_EXISTS, "target exists")
        dst = os.path.join(parent.host_path, self.host_name(last))
        try:
            os.rename(src.host_path, dst)
        except OSError as exc:
            raise error_from_os(exc)
        sidecar_move(os.path.dirname(src.host_path), os.path.basename(src.host_path),
                     os.path.dirname(dst), os.path.basename(dst))
        self.activity("renamed %s to %s" % (self.shown(src.host_path), self.shown(dst)))
        return b""

    def op_fsinfo(self, r):
        entry = self.resolve(r.str())
        path = entry.host_path if entry.share else self.config.shares[0].root
        try:
            usage = shutil.disk_usage(path)
        except OSError as exc:
            raise error_from_os(exc)
        return struct.pack("<QQ", usage.total, usage.free)

    def op_ping(self, r):
        return bytes(r.rest())

    def op_setattr(self, r):
        """Sets or clears the read-only and hidden attributes picked by mask."""
        self.require_writable(None)
        entry = self.resolve(r.str())
        attr = r.u8()
        mask = r.u8()
        if entry.virtual or entry.host_path == entry.share.root:
            raise PCDriveError(ST_DENIED, "cannot change a share")
        self.require_writable(entry.share)
        if mask & ~(A_READ_ONLY | A_HIDDEN):
            raise PCDriveError(ST_INVALID, "unknown attribute")
        try:
            set_host_attrs(entry.host_path,
                           bool(attr & A_READ_ONLY) if mask & A_READ_ONLY else None,
                           bool(attr & A_HIDDEN) if mask & A_HIDDEN else None)
        except OSError as exc:
            raise error_from_os(exc)
        changes = []
        if mask & A_READ_ONLY:
            changes.append("locked" if attr & A_READ_ONLY else "unlocked")
        if mask & A_HIDDEN:
            changes.append("hid" if attr & A_HIDDEN else "unhid")
        self.activity("%s %s" % (" and ".join(changes), self.shown(entry.host_path)))
        return b""

    OPS = {
        OP_HELLO: op_hello, OP_STAT: op_stat, OP_LIST: op_list, OP_OPEN: op_open,
        OP_READ: op_read, OP_WRITE: op_write, OP_CLOSE: op_close,
        OP_TRUNCATE: op_truncate, OP_MKDIR: op_mkdir, OP_DELETE: op_delete,
        OP_RENAME: op_rename, OP_FSINFO: op_fsinfo, OP_PING: op_ping, OP_SETATTR: op_setattr,
    }
    NAMES = {OP_HELLO: "HELLO", OP_STAT: "STAT", OP_LIST: "LIST", OP_OPEN: "OPEN",
             OP_READ: "READ", OP_WRITE: "WRITE", OP_CLOSE: "CLOSE", OP_TRUNCATE: "TRUNCATE",
             OP_MKDIR: "MKDIR", OP_DELETE: "DELETE", OP_RENAME: "RENAME",
             OP_FSINFO: "FSINFO", OP_PING: "PING", OP_SETATTR: "SETATTR"}

    def dispatch(self, op, payload):
        """Runs one request; returns (status, payload, close_connection)."""
        func = self.OPS.get(op)
        if func is None:
            return ST_UNSUPPORTED, b"unknown operation", False
        if op != OP_HELLO and not self.hello_done:
            return ST_PROTOCOL, b"HELLO first", True
        try:
            return ST_OK, func(self, Reader(payload)), False
        except PCDriveError as exc:
            close = exc.status in (ST_AUTH, ST_PROTOCOL)
            return exc.status, exc.message.encode("utf-8", "replace")[:200], close

    def close_all(self):
        for fd, _, _ in self.handles.values():
            try:
                os.close(fd)
            except OSError:
                pass
        self.handles.clear()


# --------------------------------------------------------------------------
# Network
# --------------------------------------------------------------------------

def human_size(n):
    if n < 1024:
        return "%d bytes" % n
    if n < 1024 * 1024:
        return "%.1f KB" % (n / 1024.0)
    return "%.1f MB" % (n / (1024.0 * 1024.0))


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        sock = self.request
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        peer = "%s:%d" % self.client_address[:2]
        self.server.log(1, "connection from %s" % peer)
        session = Session(self.server)
        session.peer = self.client_address[0]
        self.server.client_joined(peer, sock)
        try:
            while True:
                header = recv_exact(sock, HEADER.size)
                if header is None:
                    break
                length, op, _status, tag = HEADER.unpack(header)
                if length > MAX_PAYLOAD:
                    self.server.log(1, "%s: frame too long (%d), closing" % (peer, length))
                    break
                payload = recv_exact(sock, length) if length else b""
                if payload is None:
                    break
                t0 = time.perf_counter()
                status, reply, close = session.dispatch(op, payload)
                sock.sendall(HEADER.pack(len(reply), op, status, tag) + reply)
                self.server.client_request(peer, length + len(reply))
                if self.server.verbose >= 2:
                    self.server.log(2, "%s %s %d bytes -> status %d, %d bytes, %.1f ms" % (
                        peer, Session.NAMES.get(op, "op%02x" % op), length, status, len(reply),
                        (time.perf_counter() - t0) * 1000))
                elif status not in (ST_OK, ST_NOT_FOUND):
                    self.server.log(1, "%s %s -> status %d %s" % (
                        peer, Session.NAMES.get(op, "op%02x" % op), status,
                        reply.decode("utf-8", "replace")))
                if close:
                    break
        except (ConnectionError, socket.timeout, OSError) as exc:
            self.server.log(1, "%s: %s" % (peer, exc))
        finally:
            session.close_all()
            self.server.client_left(peer)
            self.server.log(1, "%s disconnected" % peer)


class Server(socketserver.ThreadingTCPServer):
    # SO_REUSEADDR: on Linux and macOS it lets a restarted server take its port back
    # at once from connections still in TIME_WAIT. On Windows it lets a second server
    # take a port that another one listens on, with no error, and the clients keep
    # reaching the first; Windows rebinds past TIME_WAIT without it anyway.
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True

    def __init__(self, config, log=None):
        """log(level, text) receives the log lines; without it they go to stdout."""
        self.config = config
        self.verbose = config.verbose
        self.log_lock = threading.Lock()
        self.log_sink = log
        # The connected clients, for a status display: peer -> [since, requests, bytes]
        self.clients = {}
        self.client_socks = {}  # peer -> socket, so close_clients() can end them
        family = socket.AF_INET6 if ":" in config.bind else socket.AF_INET
        self.address_family = family
        super().__init__((config.bind, config.port), Handler)

    def log(self, level, text):
        if self.verbose >= level:
            if self.log_sink:
                self.log_sink(level, text)
                return
            with self.log_lock:
                print(time.strftime("%H:%M:%S"), text, flush=True)

    def client_joined(self, peer, sock=None):
        with self.log_lock:
            self.clients[peer] = [time.time(), 0, 0]
            if sock is not None:
                self.client_socks[peer] = sock

    def client_request(self, peer, nbytes):
        with self.log_lock:
            entry = self.clients.get(peer)
            if entry:
                entry[1] += 1
                entry[2] += nbytes

    def client_left(self, peer):
        with self.log_lock:
            self.clients.pop(peer, None)
            self.client_socks.pop(peer, None)

    def close_clients(self, wait=2.0):
        """Ends every open connection, after shutdown() has stopped new ones.

        The handler threads are daemons that server_close() does not wait for, so
        without this a connected client would keep its session, with the settings
        it was started with. Each handler closes its files on the way out; this
        waits up to `wait` seconds for them to finish.
        """
        with self.log_lock:
            socks = list(self.client_socks.values())
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with self.log_lock:
                if not self.client_socks:
                    return True
            time.sleep(0.02)
        return False

    def client_list(self):
        """[(peer, since, requests, bytes)], oldest first."""
        with self.log_lock:
            return sorted(((p,) + tuple(v) for p, v in self.clients.items()), key=lambda c: c[1])


def local_address_to(ip):
    """This PC's address that a datagram to ip leaves from (none is sent), or None."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((ip, 9))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def discovery_responder(config, log, stop=None):
    """Answers 'PCDRIVE?' datagrams on the server port, so clients can find us.

    Runs until stop (a threading.Event) is set, or for ever without one. The socket
    listens on all addresses even with --bind: on Linux and macOS a socket bound to
    one address gets no broadcasts. With --bind only requests that reach this PC
    through that address are answered."""
    only = None if config.bind in ("0.0.0.0", "::", "") else config.bind
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", config.port))
    except OSError as exc:
        log(1, "discovery off: %s" % exc)
        return
    if stop is not None:
        sock.settimeout(0.5)
    reply = ("PCDRIVE1 %d %s" % (config.port, config.name)).encode("utf-8")
    while stop is None or not stop.is_set():
        try:
            data, addr = sock.recvfrom(256)
        except socket.timeout:
            continue
        except OSError:
            break
        if data.startswith(b"PCDRIVE?"):
            if only and local_address_to(addr[0]) != only:
                continue  # it came in on another network card
            sock.sendto(reply, addr)
            log(2, "discovery request from %s" % addr[0])
    sock.close()


def parse_shares(specs):
    shares = []
    for spec in specs:
        name, sep, path = spec.partition("=")
        if sep and name and not any(c in name for c in "/\\:"):
            shares.append(Share(name, path))
        else:
            shares.append(Share(os.path.basename(os.path.normpath(spec)) or "share", spec))
    names = [s.name.lower() for s in shares]
    if len(set(names)) != len(names):
        raise SystemExit("share names must differ: %s" % ", ".join(s.name for s in shares))
    return shares


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Share folders on this computer with an Ultimate (PC Drive server).")
    ap.add_argument("shares", nargs="+", metavar="[NAME=]FOLDER",
                    help="folder to share; give several as NAME=FOLDER")
    ap.add_argument("-w", "--writable", action="store_true",
                    help="allow the machines to write, rename and delete in every share "
                         "(default: read-only)")
    ap.add_argument("--write", action="append", default=[], metavar="NAME",
                    help="allow writing in this share only; give it again for more")
    ap.add_argument("-p", "--port", type=int, default=DEFAULT_PORT, help="TCP port (default 6510)")
    ap.add_argument("-b", "--bind", default="0.0.0.0", help="address to listen on (default all)")
    ap.add_argument("--password", default=os.environ.get("PCDRIVE_PASSWORD", ""),
                    help="password the Ultimate must send (default none; or set PCDRIVE_PASSWORD)")
    ap.add_argument("--name", default=socket.gethostname(), help="server name shown to clients")
    ap.add_argument("--follow-links", action="store_true",
                    help="follow links that lead outside the shared folders")
    ap.add_argument("--no-discovery", action="store_true", help="don't answer LAN discovery")
    ap.add_argument("-v", "--verbose", action="count", default=1,
                    help="more logging (-v logs every request)")
    ap.add_argument("-q", "--quiet", action="store_true", help="log errors only")
    ap.add_argument("--pclink", action="append", default=[],
                    metavar="HOST[:PORT]|usb[:SERIAL]|eth[:N][@ADDRESS]",
                    help="also serve the shares to IDE64 IDEDOS over PCLink: connect to the "
                         "Ultimate's (or VICE's) PCLink port, default 64245, like ideservd "
                         "-m vice; or 'usb' for an IDE64 cartridge's USB device on this PC "
                         "(optionally its serial number, or a tty path); or 'eth' for a C64 "
                         "with an RR-Net/ETH64 on this network, like ideservd -m eth (UDP "
                         "port 64000+N; @ADDRESS picks this PC's network card); give it "
                         "again for more machines")
    ap.add_argument("--pclink-images", action="store_true",
                    help="with --pclink: list .d64/.d71/.d81 files and IDE64 .hdd disks (CFS) as "
                         "folders that IDEDOS can "
                         "CD into and LOAD from (read-only inside, but see "
                         "--pclink-image-writes)")
    ap.add_argument("--pclink-image-writes", action="store_true",
                    help="with --pclink-images: IDEDOS can also SAVE, scratch, MD and RD "
                         "inside .hdd disks in writable shares (.d64/.d71/.d81 stay "
                         "read-only)")
    ap.add_argument("--pclink-names", choices=("dot", "comma", "whole"), default="dot",
                    help="with --pclink: how PC names show to the C64. dot (default): "
                         "GAME.PRG is GAME, type PRG, and a saved PRG becomes GAME.PRG; comma: "
                         "the same, but saved as GAME,PRG; whole: dots stay in the name, every "
                         "file without a ,TYPE is a PRG, and a saved PRG has no extension")
    ap.add_argument("--no-pcdrive", action="store_true",
                    help="don't run the PC Drive listener (with --pclink: PCLink only)")
    config = ap.parse_args(argv)
    if config.quiet:
        config.verbose = 0
    if config.no_pcdrive and not config.pclink:
        ap.error("--no-pcdrive needs at least one --pclink")
    config.shares = parse_shares(config.shares)
    for name in config.write:
        found = [s for s in config.shares if s.name.lower() == name.lower()]
        if not found:
            ap.error("--write %s: no share has that name (shares: %s)"
                     % (name, ", ".join(s.name for s in config.shares)))
        found[0].writable = True

    log_lock = threading.Lock()

    def log(level, text):
        if config.verbose >= level:
            with log_lock:
                print(time.strftime("%H:%M:%S"), text, flush=True)

    def access(share):
        return "writable" if (config.writable if share.writable is None else share.writable) \
            else "read-only"

    for share in config.shares:
        log(1, "sharing %-10s %s (%s)" % (share.name, share.root, access(share)))
    stop = threading.Event()
    if config.pclink:
        import pclink
        for target in config.pclink:
            try:
                pclink.start_link(config.shares, target, config.writable, config.follow_links,
                                  log, config.verbose >= 2, stop, images=config.pclink_images,
                                  nameconversion=pclink.NAME_CONVERSIONS[config.pclink_names],
                                  image_writes=config.pclink_images
                                  and config.pclink_image_writes)
            except ValueError as exc:
                ap.error("--pclink: %s" % exc)
            log(1, "PCLink to %s" % pclink.target_name(target))
    if config.no_pcdrive:
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
        stop.set()
        return 0

    server = Server(config)
    server.log(1, "PC Drive server on port %d%s" % (
        config.port, ", password set" if config.password else ""))
    if not config.no_discovery:
        threading.Thread(target=discovery_responder, args=(config, server.log), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
