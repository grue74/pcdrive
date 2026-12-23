#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""pclink.py - IDE64 PCLink server core, a Python translation of ideservd 0.35i.

This module serves PC folders to IDEDOS over PCLink, as a drop-in replacement
for `ideservd -m vice`. It connects as a TCP client to a "VICE USB server"
(VICE's IDE64 FT245 emulation, or the Ultimate's FT245 bridge), port 64245 by
default, and speaks the raw FT245 FIFO byte stream.

It is a translation of the protocol core of ideservd 0.35i (20250524):
ideservd.c (serve, the command channel, CD/MD/RD/S/CP), normal.c and compat.c
(both command sets), directory.c, path.c, partition.c, buffer.c, crc8.c,
petscii.c, shorten.c, the name handling of utf8.c, and the TCP driver vice.c
with its timeouts. The order of the C code is kept, quirks included, so that
the bytes on the wire are the same as stock ideservd sends. Differences, all on
purpose:

- PC folders come from the PC Drive share list (pcdrive_server.py); share N is
  partition N, named after the share.
- Paths are kept as a root plus a list of names, never as a free string, and
  every file system call checks that it stays inside its share (links that lead
  out are hidden and refused unless follow_links is set).
- A read-only share refuses every change with "26, WRITE PROTECT ON".
- On Windows, names the C64 creates go through the same rule as PC Drive: no
  reserved device names (CON, NUL, ...) and no trailing dot or space. Stock
  ideservd creates such files through \\\\?\\ paths.
- The identify reply (U9/UI, status 73) names this server.
- Appending (",A") appends on every system. The Windows build of ideservd
  opens the file without O_APPEND and so writes over its start.
- Rename is not implemented, as in stock ideservd ("31, UNKNOWN COMMAND").
- Left out: the parallel, X1541, PC64, RS-232 and USB/FTDI drivers, the Win32
  GUI and the log back ends. The driver layer (class Driver) is kept; the
  ethernet driver eth.c is in pclink_eth.py, and the ethernet branches of
  normal.c and compat.c (no frame bytes or CRC, other reply layouts, data in
  the same telegram) are translated here, keyed on d.mode == M_ETHERNET.

Original copyright and credits of ideservd:

 ideservd.c - A mostly working PCLink server for IDEDOS 0.9x

 Written by
  Kajtar Zsolt <soci@c64.rulez.org>
 Win32 port by
  Josef Soucek <josef.soucek@ide64.org>
 Serial support by
  Borsanyi Attila <bigfoot@axelero.hu>
 Serial fixes by
  Silver Dream <silverdr@inet.com.pl>

    This file is part of IDEDOS the IDE64 disk operating system
    See README for copyright notice.

    This program is free software; you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation; either version 2 of the License, or
    (at your option) any later version.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU General Public License for more details.

    You should have received a copy of the GNU General Public License
    along with this program; if not, write to the Free Software
    Foundation, Inc., 59 Temple Place, Suite 330, Boston, MA  02111-1307  USA

Python translation for the 1541 Ultimate project (PC Drive), under the same
licence (GPL version 2 or any later version).
"""

import errno
import os
import select
import socket
import stat as stat_mod
import sys
import threading
import time

import cbm_image
import cfs_image
import hostattrs

VERSION2 = "0.35I"
DEFAULT_PORT = 64245            # vice.c SERVER_PORT
DOS_VERSION_TEXT = b"PCDRIVE 0.35I COMPAT"   # stock: "IDESERV 0.35I PCLINK" (same length)
LINK_DEPTH = 8  # links followed one after another before PATH NOT FOUND (a loop)
PARTITION_NUM = 26

WINDOWS = os.name == "nt"

if sys.platform in ("win32", "cygwin"):
    SYSTEMNAME = b"WIN32"
elif sys.platform.startswith("freebsd"):
    SYSTEMNAME = b"FRBSD"
elif sys.platform.startswith("openbsd"):
    SYSTEMNAME = b"OPBSD"
elif sys.platform.startswith("netbsd"):
    SYSTEMNAME = b"NTBSD"
elif sys.platform.startswith("linux"):
    SYSTEMNAME = b"LINUX"
elif sys.platform == "darwin":
    SYSTEMNAME = b"MACOS"
elif sys.platform.startswith("haiku"):
    SYSTEMNAME = b"HAIKU"
else:
    SYSTEMNAME = b"PCLNK"

# ideservd.h
FLAG_USE_CRC = 1
FLAG_USE_PADDING = 2
FLAG_VERBOSE = 4
FLAG_DEBUG = 8

ER_OK = 0
ER_FILES_SCRATCHED = 1
ER_PARTITION_SELECTED = 2
ER_READ_ERROR = 23
ER_WRITE_ERROR = 25
ER_WRITE_PROTECT_ON = 26
ER_ACCESS_DENIED = 27
ER_UNKNOWN_COMMAND = 31
ER_SYNTAX_ERROR = 30
ER_INVALID_FILENAME = 33
ER_MISSING_FILENAME = 34
ER_PATH_NOT_FOUND = 39
ER_FRAME_ERROR = 41
ER_CRC_ERROR = 42
ER_FILE_NOT_FOUND = 62
ER_FILE_EXISTS = 63
ER_FILE_TYPE_MISMATCH = 64
ER_NO_CHANNEL = 70
ER_PARTITION_FULL = 72
ER_DOS_VERSION = 73
ER_DRIVE_NOT_READY = 74
ER_SELECTED_PARTITION_ILLEGAL = 77
ER_UNKNOWN_ERROR = 80

_MESSAGES = {
    ER_OK: b"OK",
    ER_FILES_SCRATCHED: b"FILES SCRATCHED",
    ER_PARTITION_SELECTED: b"PARTITION SELECTED",
    ER_WRITE_PROTECT_ON: b"WRITE PROTECT ON",
    ER_ACCESS_DENIED: b"ACCESS DENIED",
    ER_UNKNOWN_COMMAND: b"UNKNOWN COMMAND",
    ER_SYNTAX_ERROR: b"SYNTAX ERROR",
    ER_INVALID_FILENAME: b"SYNTAX ERROR",
    ER_MISSING_FILENAME: b"SYNTAX ERROR",
    ER_PATH_NOT_FOUND: b"PATH NOT FOUND",
    ER_FRAME_ERROR: b"FRAME ERROR",
    ER_CRC_ERROR: b"CRC ERROR",
    ER_FILE_NOT_FOUND: b"FILE NOT FOUND",
    ER_FILE_EXISTS: b"FILE EXISTS",
    ER_FILE_TYPE_MISMATCH: b"FILE TYPE MISMATCH",
    ER_NO_CHANNEL: b"NO CHANNEL",
    ER_PARTITION_FULL: b"PARTITION FULL",
    ER_DOS_VERSION: DOS_VERSION_TEXT,
    ER_DRIVE_NOT_READY: b"DRIVE NOT READY",
    ER_SELECTED_PARTITION_ILLEGAL: b"SELECTED PARTITION ILLEGAL",
}

# directory.h
A_CLOSED = 0x80
A_DELETEABLE = 0x40
A_READABLE = 0x20
A_WRITEABLE = 0x10
A_EXECUTEABLE = 0x08
A_DEL = 0x00
A_NORMAL = 0x01
A_REL = 0x02
A_DIR = 0x03
A_LNK = 0x04
A_ANY = 0x07

# nameconversion.h
NC_FORCECOMMA = 0
NC_IGNOREDOT = 1
NC_FORCEDOT = 2
# --pclink-names and the window's option: how PC names and C64 names and types meet
NAME_CONVERSIONS = {"dot": NC_FORCEDOT, "comma": NC_FORCECOMMA, "whole": NC_IGNOREDOT}

# buffer.h
CM_CLOSED = 0
CM_DIR = 1
CM_FILE = 2
CM_COMPAT = 3
CM_ERR = 4

# compat.c
OPEN_RONLY = 0
OPEN_STATUS = 2
OPEN_WONLY = 4
OPEN_ERR = 6

# driver.h
DRIVER_SUCCESS = 0
DRIVER_ENODEV = -1
DRIVER_EIO = -2
DRIVER_EINTR = -3
EOF = -1

M_VICE = "vice"
M_ETHERNET = "eth"

U32 = 0xFFFFFFFF


# --------------------------------------------------------------------------
# crc8.c
# --------------------------------------------------------------------------

_CRC8 = bytes((
    0x00, 0x5e, 0xbc, 0xe2, 0x61, 0x3f, 0xdd, 0x83,
    0xc2, 0x9c, 0x7e, 0x20, 0xa3, 0xfd, 0x1f, 0x41,
    0x9d, 0xc3, 0x21, 0x7f, 0xfc, 0xa2, 0x40, 0x1e,
    0x5f, 0x01, 0xe3, 0xbd, 0x3e, 0x60, 0x82, 0xdc,
    0x23, 0x7d, 0x9f, 0xc1, 0x42, 0x1c, 0xfe, 0xa0,
    0xe1, 0xbf, 0x5d, 0x03, 0x80, 0xde, 0x3c, 0x62,
    0xbe, 0xe0, 0x02, 0x5c, 0xdf, 0x81, 0x63, 0x3d,
    0x7c, 0x22, 0xc0, 0x9e, 0x1d, 0x43, 0xa1, 0xff,
    0x46, 0x18, 0xfa, 0xa4, 0x27, 0x79, 0x9b, 0xc5,
    0x84, 0xda, 0x38, 0x66, 0xe5, 0xbb, 0x59, 0x07,
    0xdb, 0x85, 0x67, 0x39, 0xba, 0xe4, 0x06, 0x58,
    0x19, 0x47, 0xa5, 0xfb, 0x78, 0x26, 0xc4, 0x9a,
    0x65, 0x3b, 0xd9, 0x87, 0x04, 0x5a, 0xb8, 0xe6,
    0xa7, 0xf9, 0x1b, 0x45, 0xc6, 0x98, 0x7a, 0x24,
    0xf8, 0xa6, 0x44, 0x1a, 0x99, 0xc7, 0x25, 0x7b,
    0x3a, 0x64, 0x86, 0xd8, 0x5b, 0x05, 0xe7, 0xb9,
    0x8c, 0xd2, 0x30, 0x6e, 0xed, 0xb3, 0x51, 0x0f,
    0x4e, 0x10, 0xf2, 0xac, 0x2f, 0x71, 0x93, 0xcd,
    0x11, 0x4f, 0xad, 0xf3, 0x70, 0x2e, 0xcc, 0x92,
    0xd3, 0x8d, 0x6f, 0x31, 0xb2, 0xec, 0x0e, 0x50,
    0xaf, 0xf1, 0x13, 0x4d, 0xce, 0x90, 0x72, 0x2c,
    0x6d, 0x33, 0xd1, 0x8f, 0x0c, 0x52, 0xb0, 0xee,
    0x32, 0x6c, 0x8e, 0xd0, 0x53, 0x0d, 0xef, 0xb1,
    0xf0, 0xae, 0x4c, 0x12, 0x91, 0xcf, 0x2d, 0x73,
    0xca, 0x94, 0x76, 0x28, 0xab, 0xf5, 0x17, 0x49,
    0x08, 0x56, 0xb4, 0xea, 0x69, 0x37, 0xd5, 0x8b,
    0x57, 0x09, 0xeb, 0xb5, 0x36, 0x68, 0x8a, 0xd4,
    0x95, 0xcb, 0x29, 0x77, 0xf4, 0xaa, 0x48, 0x16,
    0xe9, 0xb7, 0x55, 0x0b, 0x88, 0xd6, 0x34, 0x6a,
    0x2b, 0x75, 0x97, 0xc9, 0x4a, 0x14, 0xf6, 0xa8,
    0x74, 0x2a, 0xc8, 0x96, 0x15, 0x4b, 0xa9, 0xf7,
    0xb6, 0xe8, 0x0a, 0x54, 0xd7, 0x89, 0x6b, 0x35,
))


class Crc:
    """The CRC-8 that frames use when the command byte has bit 7 set."""

    def __init__(self):
        self.crc = 0

    def clear(self):
        self.crc = 0

    def first(self, i):
        self.crc = _CRC8[i & 0xff]

    def add_byte(self, data):
        self.crc = _CRC8[self.crc ^ (data & 0xff)]

    def add_block(self, data):
        crc = self.crc
        for b in data:
            crc = _CRC8[crc ^ b]
        self.crc = crc

    def get(self):
        return self.crc


def crc8(data, first=None):
    """The CRC of a block, for clients and tests."""
    c = Crc()
    if first is not None:
        c.first(first)
    c.add_block(data)
    return c.get()


# --------------------------------------------------------------------------
# petscii.c
# --------------------------------------------------------------------------

_LATINCONV1 = bytes((
    0xc1, 0xc1, 0xc1, 0xc1, 0xc1, 0xc1, 0xa4, 0xc3, 0xc5, 0xc5, 0xc5, 0xc5, 0xc9,
    0xc9, 0xc9, 0xc9, 0xa4, 0xce, 0xcf, 0xcf, 0xcf, 0xcf, 0xcf, 0xa4, 0xa4, 0xd5,
    0xd5, 0xd5, 0xd5, 0xd9, 0xa4, 0xa4, 0x41, 0x41, 0x41, 0x41, 0x41, 0x41, 0xa4,
    0x43, 0x45, 0x45, 0x45, 0x45, 0x49, 0x49, 0x49, 0x49, 0xa4, 0x4e, 0x4f, 0x4f,
    0x4f, 0x4f, 0x4f, 0xa4, 0xa4, 0x55, 0x55, 0x55, 0x55, 0x59, 0xa4, 0x59, 0xc1,
    0x41, 0xc1, 0x41, 0xc1, 0x41, 0xc3, 0x43, 0xc3, 0x43, 0xc3, 0x43, 0xc3, 0x43,
    0xc4, 0x44, 0xa4, 0xa4, 0xc5, 0x45, 0xc5, 0x45, 0xc5, 0x45, 0xc5, 0x45, 0xc5,
    0x45, 0xc7, 0x47, 0xc7, 0x47, 0xc7, 0x47, 0xc7, 0x47, 0xc8, 0x48, 0xa4, 0xa4,
    0xc9, 0x49, 0xc9, 0x49, 0xc9, 0x49, 0xc9, 0x49, 0xc9, 0xa4, 0xa4, 0xa4, 0xca,
    0x4a, 0xcb, 0x4b, 0xa4, 0xcc, 0x4c, 0xcc, 0x4c, 0xcc, 0x4c, 0xa4, 0xa4, 0xa4,
    0xa4, 0xce, 0x4e, 0xce, 0x4e, 0xce, 0x4e, 0xa4, 0xa4, 0xa4, 0xcf, 0x4f, 0xcf,
    0x4f, 0xcf, 0x4f, 0xa4, 0xa4, 0xd2, 0x52, 0xd2, 0x52, 0xd2, 0x52, 0xd3, 0x53,
    0xd3, 0x53, 0xd3, 0x53, 0xd3, 0x53, 0xd4, 0x54, 0xd4, 0x54, 0xa4, 0xa4, 0xd5,
    0x55, 0xd5, 0x55, 0xd5, 0x55, 0xd5, 0x55, 0xd5, 0x55, 0xd5, 0x55, 0xd7, 0x57,
    0xd9, 0x59, 0xd9, 0xda, 0x5a, 0xda, 0x5a, 0xda, 0x5a, 0xa4, 0xa4, 0xa4, 0xa4,
    0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4,
    0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4,
    0xa4, 0xa4, 0xa4, 0xcf, 0x4f, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4,
    0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xd5, 0x55, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4,
    0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4,
    0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xc1, 0x41, 0xc9, 0x49,
    0xcf, 0x4f, 0xd5, 0x55, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4,
    0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xc7, 0x47, 0xcb, 0x4b, 0xcf,
    0x4f, 0xa4, 0xa4, 0xa4, 0xa4, 0x4a, 0xa4, 0xa4, 0xa4, 0xc7, 0x47, 0xa4, 0xa4,
    0xce, 0x4e, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xc1, 0x41, 0xc1, 0x41, 0xc5,
    0x45, 0xc5, 0x45, 0xc9, 0x49, 0xc9, 0x49, 0xcf, 0x4f, 0xcf, 0x4f, 0xd2, 0x52,
    0xd2, 0x52, 0xd5, 0x55, 0xd5, 0x55, 0xd3, 0x53, 0xd4, 0x54, 0xa4, 0xa4, 0xc8,
    0x48, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xc1, 0x41, 0xc5, 0x45, 0xa4, 0xa4,
    0xa4, 0xa4, 0xcf, 0x4f, 0xa4, 0xa4, 0xd9, 0x59,
))

_LATINCONV2 = bytes((
    0xc1, 0x41, 0xc2, 0x42, 0xc2, 0x42, 0xc2, 0x42, 0xa4, 0xa4, 0xc4, 0x44, 0xc4,
    0x44, 0xc4, 0x44, 0xc4, 0x44, 0xc4, 0x44, 0xa4, 0xa4, 0xa4, 0xa4, 0xc5, 0x45,
    0xc5, 0x45, 0xa4, 0xa4, 0xc6, 0x46, 0xc7, 0x47, 0xc8, 0x48, 0xc8, 0x48, 0xc8,
    0x48, 0xc8, 0x48, 0xc8, 0x48, 0xc9, 0x49, 0xa4, 0xa4, 0xcb, 0x4b, 0xcb, 0x4b,
    0xcb, 0x4b, 0xcc, 0x4c, 0xa4, 0xa4, 0xcc, 0x4c, 0xcc, 0x4c, 0xcd, 0x4d, 0xcd,
    0x4d, 0xcd, 0x4d, 0xce, 0x4e, 0xce, 0x4e, 0xce, 0x4e, 0xce, 0x4e, 0xa4, 0xa4,
    0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xd0, 0x50, 0xd0, 0x50, 0xd2, 0x52, 0xd2,
    0x52, 0xa4, 0xa4, 0xd2, 0x52, 0xd3, 0x53, 0xd3, 0x53, 0xa4, 0xa4, 0xa4, 0xa4,
    0xa4, 0xa4, 0xd4, 0x54, 0xd4, 0x54, 0xd4, 0x54, 0xd4, 0x54, 0xd5, 0x55, 0xd5,
    0x55, 0xd5, 0x55, 0xa4, 0xa4, 0xa4, 0xa4, 0xd6, 0x56, 0xd6, 0x56, 0xd7, 0x57,
    0xd7, 0x57, 0xd7, 0x57, 0xd7, 0x57, 0xd7, 0x57, 0xd8, 0x58, 0xd8, 0x58, 0xd9,
    0x59, 0xda, 0x5a, 0xda, 0x5a, 0xda, 0x5a, 0x48, 0x54, 0x57, 0x59, 0xa4, 0xa4,
    0xa4, 0xa4, 0xa4, 0xa4, 0xc1, 0x41, 0xc1, 0x41, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4,
    0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4,
    0xa4, 0xa4, 0xc5, 0x45, 0xc5, 0x45, 0xc5, 0x45, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4,
    0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xc9, 0x49, 0xc9, 0x49, 0xcf, 0x4f, 0xcf, 0x4f,
    0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4,
    0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xd5, 0x55, 0xd5, 0x55, 0xa4, 0xa4,
    0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xa4, 0xd9, 0x59, 0xd9, 0x59, 0xd9,
    0x59, 0xd9, 0x59,
))

_U2P = {
    0x005b: 0x5b, 0x005d: 0x5d, 0x005f: 0xa4, 0x00a0: 0xa0, 0x00a3: 0x5c,
    0x03c0: 0xff, 0x2039: 0x3c, 0x203a: 0x3e, 0x2190: 0x5f, 0x2191: 0x5e,
    0x2215: 0x2f, 0x2500: 0xc0, 0x2502: 0xdd, 0x250c: 0xb0, 0x2510: 0xae,
    0x2514: 0xad, 0x2518: 0xbd, 0x251c: 0xab, 0x2524: 0xb3, 0x252c: 0xb2,
    0x2534: 0xb1, 0x253c: 0xdb, 0x2582: 0xaf, 0x2583: 0xb9, 0x2584: 0xa2,
    0x258c: 0xa1, 0x258d: 0xb5, 0x258e: 0xb4, 0x258f: 0xa5, 0x2592: 0xa6,
    0x2594: 0xa3, 0x2595: 0xa7, 0x2596: 0xbb, 0x2597: 0xac, 0x2598: 0xbe,
    0x259a: 0xbf, 0x259d: 0xbc, 0x2713: 0xba, 0x27e8: 0x3c, 0x27e9: 0x3e,
    0x1fb82: 0xb7, 0x1fb83: 0xb8, 0x1fb87: 0xaa, 0x1fb88: 0xb6, 0x1fb8c: 0xdc,
    0x1fb8f: 0xa8, 0x1fb98: 0xdf, 0x1fb99: 0xa9,
}

_P2U = {
    0x5b: 0x005b, 0x5c: 0x00a3, 0x5d: 0x005d, 0x5e: 0x2191, 0x5f: 0x2190,
    0xa0: 0x00a0, 0xa1: 0x258c, 0xa2: 0x2584, 0xa3: 0x2594, 0xa4: 0x005f,
    0xa5: 0x258f, 0xa6: 0x2592, 0xa7: 0x2595, 0xa8: 0x1fb8f, 0xa9: 0x1fb99,
    0xaa: 0x1fb87, 0xab: 0x251c, 0xac: 0x2597, 0xad: 0x2514, 0xae: 0x2510,
    0xaf: 0x2582, 0xb0: 0x250c, 0xb1: 0x2534, 0xb2: 0x252c, 0xb3: 0x2524,
    0xb4: 0x258e, 0xb5: 0x258d, 0xb6: 0x1fb88, 0xb7: 0x1fb82, 0xb8: 0x1fb83,
    0xb9: 0x2583, 0xba: 0x2713, 0xbb: 0x2596, 0xbc: 0x259d, 0xbd: 0x2518,
    0xbe: 0x2598, 0xbf: 0x259a, 0xc0: 0x2500, 0xdb: 0x253c, 0xdc: 0x1fb8c,
    0xdd: 0x2502, 0xdf: 0x1fb98, 0xff: 0x03c0,
}


def unicode_to_petscii(w):
    if 0x20 <= w <= 0x40:
        return w
    if 0x41 <= w <= 0x5a:
        return w + 0x80
    if 0x61 <= w <= 0x7a:
        return w - 0x20
    if 0xe100 <= w <= 0xe1ff:
        return w - 0xe100
    r = _U2P.get(w)
    if r is not None:
        return r
    if 0xc0 <= w < 0xc0 + len(_LATINCONV1):
        return _LATINCONV1[w - 0xc0]
    if 0x1e00 <= w < 0x1e00 + len(_LATINCONV2):
        return _LATINCONV2[w - 0x1e00]
    return 0xa4


def petscii_to_unicode(c):
    if 0x20 <= c <= 0x40:
        return c if c != 0x2f else 0x2215
    if 0x41 <= c <= 0x5a:
        return c + 0x20
    if 0xc1 <= c <= 0xda:
        return c - 0x80
    r = _P2U.get(c)
    if r is not None:
        return r
    return 0xe100 + c


def text_to_petscii(text):
    """A PC string (a share name) as PETSCII bytes, the way file names are converted."""
    return bytes(unicode_to_petscii(ord(ch)) for ch in text)


# --------------------------------------------------------------------------
# shorten.c (names longer than 16 characters)
# --------------------------------------------------------------------------

def _is_upper(ch):
    return 0x41 <= ch <= 0x5a


def _delete_spaces(s):
    il = len(s)
    cnt = 0
    out = []
    hi = False
    a = ac = 0
    for pas in (0, 1):
        if pas:
            a = il - 16
            if a > cnt:
                a = cnt
            ac = cnt // 2
        for i in range(il):
            ch = s[i]
            if pas:
                if hi:
                    hi = False
                    if _is_upper(ch):
                        out.append(ch | 0x80)
                        continue
                out.append(ch)
            if not _is_upper(ch & 0x7f) and (ch ^ 0x30) >= 10:
                if not pas:
                    cnt += 1
                else:
                    ac += a
                    if ac >= cnt:
                        ac -= cnt
                        out.pop()
                        hi = True
    return out


def _delete_counted(s, counted):
    il = len(s)
    cnt = 0
    out = []
    a = ac = 0
    for pas in (0, 1):
        if pas:
            a = il - 16
            if a > cnt:
                a = cnt
            ac = cnt // 2
        for i in range(il):
            ch = s[i]
            if pas:
                out.append(ch)
            if counted(s, i, ch):
                if not pas:
                    cnt += 1
                else:
                    ac += a
                    if ac >= cnt:
                        ac -= cnt
                        out.pop()
    return out


_VOWELS = frozenset(b"AEIOU")
_VOWELS2 = frozenset(c | 0x80 for c in b"AEIOU")


def _delete_vowels(s):
    return _delete_counted(s, lambda s, i, ch: i and ch in _VOWELS)


def _delete_vowels2(s):
    return _delete_counted(s, lambda s, i, ch: i and ch in _VOWELS2)


def _delete_duplicate(s):
    return _delete_counted(s, lambda s, i, ch: ch == (s[i + 1] if i + 1 < len(s) else 0))


def _delete_any(s):
    il = len(s)
    a = il - 16
    cnt = il - 1
    ac = cnt // 2
    if a > cnt:
        a = cnt
    out = []
    for i in range(il):
        out.append(s[i])
        if not i:
            continue
        ac += a
        if ac >= cnt:
            ac -= cnt
            out.pop()
    return out


def shorten(s):
    """shorten.c: cuts a PETSCII name (a list of codes) to 16 characters."""
    tmp = list(s)
    if 0 in tmp:
        tmp = tmp[:tmp.index(0)]  # the C code works on a NUL terminated string
    for step in (_delete_spaces, _delete_vowels, _delete_vowels2, _delete_duplicate):
        tmp = step(tmp)
        if len(tmp) <= 16:
            return tmp
    return _delete_any(tmp)


# --------------------------------------------------------------------------
# directory.c: fillname and the PC name -> PETSCII conversions
# --------------------------------------------------------------------------

def _cstr(b):
    """A byte string up to its first NUL, as C sees it."""
    i = b.find(0)
    return bytes(b if i < 0 else b[:i])


_NAME_BAD = frozenset(b":=*?,")
_TYPE_BAD = frozenset(b":=*?,< ")


def fillname(filename2, ignoredot, filetype):
    """Splits a PETSCII name into the 16-character C64 name and its type.

    filename2: list of PETSCII codes; filetype: the default type (b"" or b"PRG").
    Returns (name, type) as bytes, or None when the name is empty.
    """
    j = len(filename2)
    if j == 0:
        return None
    ftype = bytearray(filetype.ljust(4, b"\0"))
    l = k = j
    j = 0
    for i in range(k):
        c = filename2[i]
        if c == 0x2e and ignoredot:
            continue
        if c in (0x2e, 0x2c):
            if i == 0:
                continue
            ftype = bytearray(4)
            l = j = i
    tmp = filename2
    if l > 16:
        tmp = shorten(filename2[:l])
        l = 16
    name = bytearray()
    for i in range(l):
        c = tmp[i] if i < len(tmp) else 0
        if c in _NAME_BAD:
            c = 0xa4
        name.append(c)
    if j:
        i = j + 1
        while i < k:
            c = filename2[i]
            if (i - j) > 3 or c == 0:
                break
            if c in _TYPE_BAD:
                c = 0xa4
            ftype[i - j - 1] = c
            i += 1
        if i - j == 2:
            ftype[1] = ftype[2] = 0xa0
    return _cstr(name), _cstr(ftype)


def _utf8_char(b, i):
    """mbrtowc in a UTF-8 locale: (code point, length) or (None, -1) when invalid."""
    c = b[i]
    if c < 0x80:
        return c, 1
    if 0xc2 <= c <= 0xdf:
        n, w = 1, c & 0x1f
    elif 0xe0 <= c <= 0xef:
        n, w = 2, c & 0x0f
    elif 0xf0 <= c <= 0xf4:
        n, w = 3, c & 0x07
    else:
        return None, -1
    for k in range(1, n + 1):
        if i + k >= len(b) or (b[i + k] & 0xc0) != 0x80:
            return None, -1
        w = (w << 6) | (b[i + k] & 0x3f)
    if (n == 2 and w < 0x800) or (n == 3 and (w < 0x10000 or w > 0x10ffff)) or 0xd800 <= w <= 0xdfff:
        return None, -1
    return w, n + 1


def _posix_topetscii(name):
    """directory.c topetscii() over a whole byte name (POSIX builds)."""
    out = []
    j = 0
    i = 0
    while i < len(name):
        c = name[i]
        if c <= 0x7e:
            if c == 0x5c and i + 1 < len(name) and name[i + 1] in (0x75, 0x55):
                w = 0
                ln = 2
                for shift in range(12 if name[i + 1] == 0x75 else 28, -1, -4):
                    d = name[i + ln] if i + ln < len(name) else 0
                    if 0x30 <= d <= 0x39:
                        w |= (d - 0x30) << shift
                    elif 0x61 <= d <= 0x66:
                        w |= (d - 0x61 + 10) << shift
                    else:
                        w = 0x5c
                        ln = 1
                        break
                    ln += 1
            else:
                w, ln = c, 1
        else:
            w, ln = _utf8_char(name, i)
            if ln < 0:
                # ideservd: "i++; j--;" - the bad byte and the character before it go
                i += 1
                j -= 1
                continue
        p = unicode_to_petscii(w)
        if j >= 0:
            del out[j:]
            out.append(p)
        j += 1
        i += ln
    return out[:max(j, 0)]


def host_to_petscii(name):
    """A PC file name as the list of PETSCII codes ideservd builds from it."""
    if isinstance(name, str):  # Windows: UTF-16 names, one code point at a time
        return [unicode_to_petscii(ord(ch)) for ch in name]
    return _posix_topetscii(name)


def petscii_to_host(lname):
    """path.c path_appendc64(): a C64 name as a PC file name (str on Windows, bytes elsewhere)."""
    if WINDOWS:
        out = []
        for c in lname:
            w = petscii_to_unicode(c)
            if w == 0x3c:
                w = 0x2039
            elif w == 0x3e:
                w = 0x203a
            out.append(chr(w))
        return "".join(out)
    out = bytearray()
    enc = sys.getfilesystemencoding()
    for c in lname:
        w = petscii_to_unicode(c)
        if w > 0x7e:
            try:
                out += chr(w).encode(enc)
            except UnicodeEncodeError:
                out += (("\\u%04x" if w <= 0xffff else "\\U%08x") % w).encode("ascii")
        else:
            out.append(w)
    return bytes(out)


# --------------------------------------------------------------------------
# path.c
# --------------------------------------------------------------------------

def _at(s, i):
    return s[i] if i < len(s) else 0


def invalid_c64name(lname):
    return any(c in b"*?:=" for c in lname)


def convertfilename(s, typek, typ=None):
    """path.c convertfilename(): returns (name, type, mode).

    typ is the type to start from (None when the caller passes no type); mode is
    None unless the string sets one.
    """
    s = _cstr(s)
    name = bytearray()
    type2 = bytearray()
    j = -1
    comma = 0
    mode2 = 0
    for ch in s:
        if ch == 0x3a:
            name = bytearray()
            comma = mode2 = 0
            j = -1
            type2 = bytearray()
            continue
        if ch == 0x2f and typek == 0:
            break
        if comma == 0:
            if ch == typek:
                comma = 1
                j = 0
                type2 = bytearray()
                continue
            if ch in (0x2c, 0x3d):
                comma = 3
                continue
            if len(name) < 16:
                name.append(ch)
        elif comma == 1:
            if ch == 0x2c:
                comma = 2
                continue
            if ch == 0x3d:
                comma = 3
                continue
            if j < 3:
                type2.append(ch)
                j += 1
        elif comma == 2:
            if ch in (0x2c, 0x3d):
                comma = 3
                continue
            mode2 = ch
            comma = 3
    if j == 1 and mode2 == 0 and type2[0] in b"WRAM":
        mode2 = type2[0]
        if mode2 == 0x57 and typ is not None and typ[:1] == b"*":
            type2[0] = 0x53
        else:
            j = -1
    if j >= 0 and typ is not None:
        if j == 1:
            t = {0x53: b"SEQ", 0x50: b"PRG", 0x55: b"USR", 0x42: b"DIR", 0x4a: b"LNK"}.get(type2[0])
            if t is not None:
                type2 = bytearray(t)
                j = 3
            else:
                type2[0] = 0x3a
        typ = bytes(type2[:j])
    mode = mode2 if mode2 else None
    return bytes(name), typ, mode


def matchname(a, b):
    """path.c matchname(): b is the pattern, with ? and *."""
    return _match(a + b"\0", 0, b + b"\0", 0)


def _fold_case(name):
    """Shifted PETSCII letters ($C1-$DA) as unshifted ones ($41-$5A)."""
    return bytes(c - 0x80 if 0xc1 <= c <= 0xda else c for c in name)


def matchname_nocase(a, b):
    """matchname() with the case of letters ignored."""
    return matchname(_fold_case(a), _fold_case(b))


def _match(a, ia, b, ib):
    while a[ia] == b[ib] or (b[ib] == 0x3f and a[ia] != 0):
        if a[ia] == 0:
            return True
        ia += 1
        ib += 1
    if b[ib] == 0x2a:
        ib += 1
        if b[ib] == 0:
            return True
        while a[ia] != 0:
            if _match(a, ia, b, ib):
                return True
            ia += 1
    return False


def _badfilename(name):
    return name in (b".", b"..")


def convertc64name(name, typ, nameconversion):
    """path.c convertc64name(): the PC name (still PETSCII) for a C64 name and type."""
    lname = bytearray(name[:16])
    if typ is None:
        return bytes(lname)
    typ = typ + b"\0\0\0"
    dot = 0x2e if nameconversion == NC_FORCEDOT else 0x2c
    if nameconversion == NC_IGNOREDOT:
        doext = typ[:3] != b"PRG"
    else:
        rest = lname[1:] if lname[:1] == b"." else lname
        doext = typ[0] != 0 or 0x2e in rest or _badfilename(bytes(lname))
    base = bytes(lname)
    while True:
        out = bytearray(base)
        if doext:
            out.append(dot)
            i = 0
            while typ[i] != 0 and i < 3:
                if i == 1 and typ[1] == 0xa0 and typ[2] == 0xa0:
                    break
                out.append(typ[i])
                i += 1
        if not _badfilename(bytes(out)):
            return bytes(out)
        doext = True
        dot = 0x2c


class HostPath:
    """path.c Path: a partition root and the PC names below it.

    The C code keeps one string and the length of its root; keeping the names
    apart means no name from the C64 can climb above the root.
    """

    __slots__ = ("root", "names", "c64_last", "floor")

    def __init__(self, root, names=(), floor=0):
        self.root = root
        self.names = list(names)
        self.c64_last = False  # the last name came from the C64, not from a listing
        self.floor = floor  # names that stay: the partition's root after CR

    def copy(self):
        return HostPath(self.root, self.names, self.floor)

    def path_root(self):
        del self.names[self.floor:]
        self.c64_last = False

    def path_parent(self):
        if len(self.names) > self.floor:
            self.names.pop()
        self.c64_last = False

    def append(self, name):
        if name:
            self.names.append(name)
            self.c64_last = False

    def appendc64(self, lname):
        name = petscii_to_host(lname)
        if name:
            self.names.append(name)
            self.c64_last = True

    def host(self):
        if not self.names:
            return self.root
        if WINDOWS:
            return self.root.rstrip("\\/") + "\\" + "\\".join(self.names)
        return self.root.rstrip(b"/") + b"/" + b"/".join(self.names)

    def __str__(self):
        h = self.host()
        return h if isinstance(h, str) else h.decode("utf-8", "replace")

    def shown(self, partitions):
        """share/folder/name for the log, the way the PC Drive log names files."""
        label = None
        for part in partitions.table.values():
            if part.root == self.root:
                label = part.label
                break
        names = [n if isinstance(n, str) else n.decode("utf-8", "replace") for n in self.names]
        if label is None:
            return str(self)
        return "/".join([label] + names)


def _win_long(path):
    """The \\\\?\\ form ideservd uses for drive paths (utf8_to_wcharpath)."""
    if len(path) >= 2 and path[1] == ":" and path[0].isalpha():
        return "\\\\?\\" + path.replace("/", "\\")
    return path


# --------------------------------------------------------------------------
# partition.c
# --------------------------------------------------------------------------

class Partition:
    """One PCLink partition: a PC folder with its own current folder."""

    def __init__(self, nr, name, root, writable=True):
        self.nr = nr
        self.name = bytes(name[:16])  # PETSCII
        try:
            real = os.path.realpath(root)
        except OSError:
            real = root
        if not WINDOWS and isinstance(real, str):
            real = os.fsencode(real)
        self.root = real
        self.writable = writable
        self.names = []  # the current folder, below root
        self.top = 0  # how many of names are the root CR set (0: the share itself)
        self.label = "partition %d" % nr  # what the log calls it

    def path(self):
        return HostPath(self.root, self.names, self.top)

    def set_path(self, path):
        self.names = list(path.names)


class Partitions:
    """partition.c: up to 26 partitions, the current one and the default one."""

    def __init__(self, partitions, default=None):
        self.table = {}
        for p in partitions:
            if 1 <= p.nr <= PARTITION_NUM and p.nr not in self.table:
                self.table[p.nr] = p
        if default is None:
            default = min(self.table) if self.table else 1
        self.default = default
        self.current = default

    def get(self, n):
        if n == 0:
            n = self.current
        if n < 1 or n > PARTITION_NUM:
            return None
        return self.table.get(n)


def partitions_from_shares(shares, writable):
    """PC Drive shares as PCLink partitions: share N is partition N, named after the share.

    A share named "partition 1" gives the same name bytes as ideservd -r.
    writable is for the shares whose own writable is None.
    """
    parts = [Partition(i + 1, text_to_petscii(s.name)[:16], s.root,
                       writable if getattr(s, "writable", None) is None else bool(s.writable))
             for i, s in enumerate(shares[:PARTITION_NUM])]
    for part, share in zip(parts, shares):
        part.label = share.name
    return Partitions(parts, default=1)


# --------------------------------------------------------------------------
# File system access, with the containment and read-only rules of PC Drive
# --------------------------------------------------------------------------

WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
WINDOWS_RESERVED.update("COM%d" % i for i in range(1, 10))
WINDOWS_RESERVED.update("LPT%d" % i for i in range(1, 10))

if WINDOWS:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _CreateFileW = _k32.CreateFileW
    _CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                             wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _CreateFileW.restype = wintypes.HANDLE
    _CloseHandle = _k32.CloseHandle
    _INVALID_HANDLE = wintypes.HANDLE(-1).value
    _WIN_ERRNO = {5: errno.EACCES, 32: errno.EACCES, 80: errno.EEXIST, 2: errno.ENOENT,
                  3: errno.ENOENT, 112: errno.ENOSPC, 123: errno.EINVAL}
    FILE_ATTRIBUTE_READONLY = 0x01
    FILE_ATTRIBUTE_HIDDEN = 0x02
    FILE_ATTRIBUTE_DIRECTORY = 0x10
    FILE_ATTRIBUTE_REPARSE_POINT = 0x400
    _LINK_TAGS = (0xA000000C, 0xA0000003)  # IO_REPARSE_TAG_SYMLINK, IO_REPARSE_TAG_MOUNT_POINT


def _fail(code):
    raise OSError(code, os.strerror(code))


class HostFile:
    """The FILE stream of a buffer, on a plain file descriptor."""

    def __init__(self, fd, append=False):
        self.fd = fd
        self.append = append

    def seek(self, pos):
        if WINDOWS and pos >= 0x80000000:
            _fail(errno.EINVAL)  # fseek() takes a 32-bit long there
        os.lseek(self.fd, pos, os.SEEK_SET)

    def read(self, n):
        chunks = []
        while n > 0:
            chunk = os.read(self.fd, n)
            if not chunk:
                break
            chunks.append(chunk)
            n -= len(chunk)
        return b"".join(chunks)

    def peek_eof(self):
        """True when the next read would hit end of file (fgetc + ungetc)."""
        c = os.read(self.fd, 1)
        if not c:
            return True
        os.lseek(self.fd, -1, os.SEEK_CUR)
        return False

    def write(self, data):
        if self.append:
            os.lseek(self.fd, 0, os.SEEK_END)
        view = memoryview(data)
        while view:
            n = os.write(self.fd, view)
            view = view[n:]

    def truncate(self, size):
        os.ftruncate(self.fd, size)

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


class ImageFile:
    """A file inside a disk image, read whole into memory; it can't be written."""

    append = False

    def __init__(self, data):
        self.data = data
        self.size = len(data)
        self.pos = 0

    def seek(self, pos):
        self.pos = pos

    def read(self, n):
        out = self.data[self.pos:self.pos + n]
        self.pos += len(out)
        return out

    def peek_eof(self):
        return self.pos >= self.size

    def write(self, data):
        _fail(errno.EROFS)

    def truncate(self, size):
        _fail(errno.EROFS)

    def close(self):
        pass


class CfsImageFile(ImageFile):
    """A file inside an IDE64 CFS image, read from the image as it is needed, and
    written into it when it was opened for writing (a cfs_image.WriteFile)."""

    def __init__(self, cfs_file):
        self.cfs = cfs_file
        self.size = cfs_file.size
        self.pos = 0
        self.append = False

    def write(self, data):
        if not isinstance(self.cfs, cfs_image.WriteFile):
            _fail(errno.EROFS)
        if self.append:
            self.pos = self.size
        try:
            _cfs_change(self.cfs.image, self.cfs.write, self.pos, data)
        finally:
            self.pos = min(self.pos + len(data), self.cfs.size)
            self.size = self.cfs.size

    def truncate(self, size):
        if not isinstance(self.cfs, cfs_image.WriteFile):
            _fail(errno.EROFS)
        try:
            _cfs_change(self.cfs.image, self.cfs.truncate, size)
        finally:
            self.size = self.cfs.size

    def read(self, n):
        n = max(0, min(n, self.size - self.pos))
        out = bytearray()
        while len(out) < n:
            index, skip = divmod(self.pos + len(out), cfs_image.SECTOR)
            out += self.cfs.sector(index)[skip:skip + n - len(out)]
        self.pos += n
        return bytes(out)

    def close(self):
        if isinstance(self.cfs, cfs_image.WriteFile):
            _cfs_change(self.cfs.image, self.cfs.close)
        else:
            self.cfs.close()


class CfsLinkFile(ImageFile):
    """A link inside an IDE64 CFS image opened for writing (",J,W" or ",LNK,W"):
    the path is gathered and written as the link when the file is closed."""

    def __init__(self, folder, name, replace):
        ImageFile.__init__(self, bytearray())
        self.folder = folder
        self.name = name
        self.replace = replace

    def write(self, data):
        if self.append:
            self.pos = self.size
        end = self.pos + len(data)
        if end > cfs_image.LINK_MAX:
            _fail(errno.ENOSPC)
        if end > len(self.data):
            self.data.extend(bytes(end - len(self.data)))
        self.data[self.pos:end] = data
        self.pos = end
        self.size = len(self.data)

    def truncate(self, size):
        del self.data[size:]
        self.size = len(self.data)

    def close(self):
        _cfs_change(self.folder.image, self.folder.write_link, self.name, bytes(self.data),
                    self.replace)


# The IDE64 .hdd images open as folders, one cfs_image.Image per file for every
# link (TCP, USB, RR-Net), so that changes from two links can't take the same
# free sector. A change holds the image's lock from its first sector until the
# file's new date is noted (_cfs_change), so no link can see the file changed by
# us and take it for a change from outside. Lock order: an image's lock, then
# _CFS_LOCK.
_CFS_LOCK = threading.Lock()
_CFS_IMAGES = {}  # normalized path: [(mtime_ns, size), Image]


def _cfs_key(path):
    return os.path.normcase(os.path.abspath(path))


def _cfs_stamp(path):
    st = os.stat(path)
    return st.st_mtime_ns, st.st_size


def _shared_cfs(host):
    """The Image of a .hdd file, the same object for every link while the file
    is unchanged (or changed only by us); a new one when something else wrote it."""
    key = _cfs_key(host)
    with _CFS_LOCK:
        hit = _CFS_IMAGES.get(key)
    if hit is not None:
        with hit[1].lock:  # waits for a change in progress to finish
            try:
                stamp = _cfs_stamp(host)
            except OSError:
                stamp = None
            with _CFS_LOCK:
                if _CFS_IMAGES.get(key) is hit and hit[0] == stamp:
                    return hit[1]
    stamp = _cfs_stamp(host)
    image = cfs_image.Image(host)
    with _CFS_LOCK:
        now = _CFS_IMAGES.get(key)
        if now is not None and now is not hit:
            return now[1]  # another link made it meanwhile
        if len(_CFS_IMAGES) >= 16:
            _CFS_IMAGES.pop(next(iter(_CFS_IMAGES)))
        _CFS_IMAGES[key] = [stamp, image]
    return image


def _cfs_change(image, how, *args):
    """Makes a change (how(*args)) under the image's lock; then lets the write
    handle go (the PC may want to move or delete the file) and notes the file's
    new date, still under the lock, so the Image stays the shared one."""
    with image.lock:
        try:
            return how(*args)
        finally:
            image.close()
            key = _cfs_key(image.path)
            with _CFS_LOCK:
                hit = _CFS_IMAGES.get(key)
                if hit is not None and hit[1] is image:
                    try:
                        hit[0] = _cfs_stamp(image.path)
                    except OSError:
                        _CFS_IMAGES.pop(key, None)


class _MemberStr(str):
    """The name of a file inside a disk image, as a path name (Windows)."""
    index = -1


class _MemberBytes(bytes):
    """The name of a file inside a disk image, as a path name (POSIX)."""
    index = -1


def image_kind(name):
    """d64/d71/d81 for a disk image name, hdd for an IDE64 disk, else None."""
    if isinstance(name, bytes):
        name = os.fsdecode(name)
    if name.lower().endswith(".hdd"):
        return "hdd"
    return cbm_image.kind_of(name)


def _member_name(petscii, index):
    text = "".join(chr(petscii_to_unicode(c)) for c in petscii) or "?"
    name = _MemberStr(text) if WINDOWS else _MemberBytes(text.encode("utf-8", "replace"))
    name.index = index
    return name


def _new_member(petscii, ftype):
    """A name not yet in a disk image (to be created): index None, and the C64
    name and type it gets."""
    name = _member_name(petscii, None)
    name.c64name = bytes(petscii)
    name.c64type = bytes(ftype)
    return name


def _is_member(name):
    return isinstance(name, (_MemberStr, _MemberBytes))


DAY_NAMES = (b"SUN.", b"MON.", b"TUES", b"WED.", b"THUR", b"FRI.", b"SAT.")


def clock_text(kind, now):
    """T-RA (kind 'A'), T-RB ('B'), T-RD ('D'): the PC's clock as IDEDOS gives its
    own (guide 15.4.8): A as text, "THUR 12/23/26 06:38:43 AM"; B and D as day of
    week (0 Sunday), year, month, date, hour 1-12, minute, second, AM 0 / PM $80,
    in BCD or plain numbers. (Reading the command channel adds the CR.)"""
    day = (now.tm_wday + 1) % 7
    hour12 = now.tm_hour % 12 or 12
    pm = now.tm_hour >= 12
    if kind == 0x41:
        return b"%s %02d/%02d/%02d %02d:%02d:%02d %s" % (
            DAY_NAMES[day], now.tm_mon, now.tm_mday, now.tm_year % 100, hour12, now.tm_min,
            now.tm_sec, b"PM" if pm else b"AM")
    values = (day, now.tm_year % 100, now.tm_mon, now.tm_mday, hour12, now.tm_min, now.tm_sec)
    if kind == 0x42:
        values = tuple((v // 10) << 4 | v % 10 for v in values)
    return bytes(values) + (b"\x80" if pm else b"\x00")


def transfer_text(nbytes, seconds):
    """'34,567 bytes in 1.23 s, 27.4 KB/s' (KB = 1024 bytes); no speed under 10 ms."""
    text = "{:,} bytes in {:.2f} s".format(nbytes, seconds)
    if seconds >= 0.01:
        text += ", %.1f KB/s" % (nbytes / seconds / 1024.0)
    return text


class Buffer:
    """buffer.h Buffer: one of the 16 channels."""

    def __init__(self, capacity=0):
        self.data = bytearray(capacity)
        self.pointer = 0
        self.size = 0
        self.file = None
        self.mode = CM_CLOSED
        self.filesize = 0
        self.filepos = 0
        self.path = None
        self.modified = 0
        self.started = 0.0  # when the open command came (time.perf_counter)
        self.nread = 0  # file bytes sent to the C64 since the open
        self.nwritten = 0  # and received from it

    def reserve(self, size):
        if len(self.data) < size:
            self.data.extend(bytes(size - len(self.data)))

    def append(self, data):
        end = self.size + len(data)
        self.reserve(end)
        self.data[self.size:end] = data
        self.size = end

    def free(self):
        self.data = bytearray()

    def close(self):
        if self.file is None:
            return
        self.file.close()
        self.file = None
        self.path = None

    def chunk(self, start, n):
        """n bytes from start; past the end of the data come zeros (ideservd over-reads there)."""
        part = bytes(self.data[start:start + n])
        return part + bytes(n - len(part))


class DirectoryEntry:
    """directory.h Directory_entry."""

    __slots__ = ("filetype", "name", "attrib", "hidden", "size", "time")

    def __init__(self):
        self.filetype = b""
        self.name = b""
        self.attrib = 0
        self.hidden = 0
        self.size = 0
        self.time = 0


class Directory:
    """directory.c: reads a PC folder in the order the OS gives, as C64 entries.

    mode 0 is a name lookup (no duplicate removal); modes 2 and 3 are listings,
    where an entry whose (name, type) was already seen is left out.
    """

    def __init__(self, server, part, path, nameconversion, mode):
        self.server = server
        self.part = part
        self.path = path.copy()
        self.nameconversion = nameconversion
        self.mode = mode
        self.seen = set()
        self.filename = None  # the PC name of the last entry read
        self.cache = {}
        self.sidecar = None  # the folder's hostattrs sidecar, read when needed
        host = path.host() if path.names or path.root else "."
        server.check_inside(part, host)
        self.image = server.image_at(part, path)
        if self.image is not None:
            # A disk image opened as a folder: its own directory, in disk order,
            # duplicates included (a drive lists them all).
            self.it = self._image_entries(host)
            self.base = host
            return
        try:
            self.it = os.scandir(_win_long(host) if WINDOWS else host)
        except OSError as exc:
            if WINDOWS and exc.errno in (errno.ENOTDIR, errno.EINVAL):
                _fail(errno.ENOENT)  # _wfindfirst on a file
            raise
        self.base = host

    def close(self):
        self.it.close()
        return 0

    def _image_entries(self, host):
        try:
            mtime = int(os.stat(_win_long(host) if WINDOWS else host).st_mtime)
        except OSError:
            mtime = 0
        cfs = isinstance(self.image, (cfs_image.Folder, cfs_image.PartitionList))
        for e in self.image.entries():
            ent = DirectoryEntry()
            ent.name = e.name.replace(b"\0", b"?")
            ent.filetype = e.type_name
            if cfs:
                # An IDE64 disk keeps the IDEDOS flags, sizes in bytes and dates
                ent.attrib = (A_READABLE if e.readable else 0) | \
                    (A_EXECUTEABLE if e.executable else 0) | \
                    (A_DELETEABLE if e.deleteable else 0) | (A_WRITEABLE if e.writeable else 0)
                ent.attrib |= {cfs_image.FTYPE_FILE: A_NORMAL, cfs_image.FTYPE_REL: A_REL,
                               cfs_image.FTYPE_DIR: A_DIR,
                               cfs_image.FTYPE_LNK: A_LNK}.get(e.ftype, 0)
                if e.closed:
                    ent.attrib |= A_CLOSED
                ent.hidden = 1 if e.hidden else 0
                ent.size = e.size
                ent.time = e.mtime if e.mtime is not None else mtime
                yield ent, _member_name(e.name, e.index)
                continue
            ent.attrib = A_READABLE | A_EXECUTEABLE
            if not e.locked:
                ent.attrib |= A_DELETEABLE | A_WRITEABLE  # writing still fails: WRITE PROTECT ON
            if e.type_code in (1, 2, 3):  # SEQ, PRG, USR: files that can be read
                ent.attrib |= A_NORMAL
            elif e.type_code == 4:
                ent.attrib |= A_REL
            if e.closed:
                ent.attrib |= A_CLOSED
            ent.size = e.blocks << 8  # the listing shows the disk's own block count
            ent.time = mtime
            yield ent, _member_name(e.name, e.index)

    def full_path(self):
        """directory_path(): the full PC path of the last entry."""
        p = self.path.copy()
        p.append(self.filename)
        return p

    def _skip_link(self, entry_path):
        return not self.server.is_inside(self.part, entry_path)

    def read(self):
        if self.image is not None:
            try:
                ent, self.filename = next(self.it)
            except StopIteration:
                self.filename = None
                return None
            return ent
        while True:
            try:
                e = next(self.it)
            except StopIteration:
                self.filename = None
                return None
            except OSError:
                self.filename = None
                return None
            ent = self._read_windows(e) if WINDOWS else self._read_posix(e)
            if ent is None:
                continue
            if self.mode > 0:
                key = (ent.name, ent.filetype)
                if key in self.seen:
                    continue
                self.seen.add(key)
            self.filename = e.name
            return ent

    def _read_windows(self, e):
        try:
            st = e.stat(follow_symlinks=False)
        except OSError:
            return None
        attrib = st.st_file_attributes
        if attrib & FILE_ATTRIBUTE_REPARSE_POINT and \
                getattr(st, "st_reparse_tag", _LINK_TAGS[0]) in _LINK_TAGS and \
                self._skip_link(os.path.join(self.base, e.name)):
            return None  # a symbolic link or junction that leads out of the share
        ent = DirectoryEntry()
        ent.time = int(st.st_mtime)
        ent.size = st.st_size & U32  # _wfindfirst64i32: a 32-bit size
        default_type = b"PRG" if self.nameconversion == NC_IGNOREDOT else b""
        ent.attrib = A_READABLE | A_EXECUTEABLE
        if not attrib & FILE_ATTRIBUTE_READONLY:
            ent.attrib |= A_DELETEABLE | A_WRITEABLE
        ent.hidden = 1 if attrib & FILE_ATTRIBUTE_HIDDEN else 0
        if self.server.extended:
            if e.name.lower().startswith(hostattrs.SIDECAR):
                return None
            if e.name.startswith("."):
                ent.hidden = 1  # hidden on the Ultimate side too
        is_dir = bool(attrib & FILE_ATTRIBUTE_DIRECTORY)
        if not is_dir and self.server.is_image_name(e.name, st.st_size, e.path):
            is_dir = True  # a disk image, opened as a folder
        filled = fillname(host_to_petscii(e.name), is_dir or self.nameconversion == NC_IGNOREDOT,
                          default_type)
        if filled is None:
            return None
        ent.name, ent.filetype = filled
        if is_dir:
            ent.filetype = b"DIR"
            ent.attrib |= A_DIR | A_CLOSED
            ent.size = 0
        else:
            ent.attrib |= A_NORMAL | A_CLOSED
        if not self.part.writable:
            ent.attrib &= ~A_WRITEABLE
        return ent

    def _access(self, path, st, kind, mask, how):
        key = (kind, st.st_mode & mask, st.st_dev, st.st_uid, st.st_gid)
        if key not in self.cache:
            self.cache = {k: v for k, v in self.cache.items() if k[0] != kind}
            self.cache[key] = os.access(path, how)
        return self.cache[key]

    def _read_posix(self, e):
        path = os.path.join(self.base, e.name)
        try:
            is_dir = e.is_dir(follow_symlinks=False)
            is_link = e.is_symlink()
            is_reg = e.is_file(follow_symlinks=False)
        except OSError:
            return None
        if is_link and self._skip_link(path):
            return None
        if is_reg and self.server.images and image_kind(e.name):
            try:
                if self.server.is_image_name(e.name, e.stat(follow_symlinks=False).st_size,
                                             e.path):
                    is_dir, is_reg = True, False  # a disk image, opened as a folder
            except OSError:
                pass
        ent = DirectoryEntry()
        st = None
        if self.mode == 0 or (self.mode < 3 and is_dir):
            ent.size = 0
            ent.time = 0
        else:
            try:
                st = os.lstat(path)
            except OSError:
                return None
            ent.size = st.st_size if st.st_size <= U32 else U32
            ent.time = int(st.st_mtime)
        default_type = b"PRG" if self.nameconversion == NC_IGNOREDOT else b""
        ent.attrib = A_DELETEABLE
        if self.mode > 2:
            if st is None:
                x_ok = os.access(path, os.X_OK)
                r_ok = os.access(path, os.R_OK)
            else:
                x_ok = self._access(path, st, "x", 0o111, os.X_OK)
                r_ok = self._access(path, st, "r", 0o444, os.R_OK)
            if x_ok:
                ent.attrib |= A_EXECUTEABLE
            if r_ok:
                ent.attrib |= A_READABLE
        if self.mode > 1:
            if st is None:
                w_ok = os.access(path, os.W_OK)
            else:
                w_ok = self._access(path, st, "w", 0o222, os.W_OK)
            if w_ok and self.part.writable:
                ent.attrib |= A_WRITEABLE
        ent.hidden = 0
        if self.server.extended:
            # the read-only and hidden flags the PC Drive server keeps (hostattrs)
            # (a file without write permission already lists without A_WRITEABLE)
            name = os.fsdecode(e.name)
            if name == hostattrs.SIDECAR:
                return None
            if self.sidecar is None:
                self.sidecar = hostattrs.sidecar_load(os.fsdecode(self.base))
            flags = self.sidecar.get(name, "")
            if "R" in flags:
                ent.attrib &= ~(A_DELETEABLE | A_WRITEABLE)
            hidden_flag = getattr(stat_mod, "UF_HIDDEN", 0)  # macOS
            ent.hidden = 1 if (name.startswith(".") or "H" in flags or (
                st is not None and getattr(st, "st_flags", 0) & hidden_flag)) else 0
        filled = fillname(host_to_petscii(e.name), is_dir or self.nameconversion == NC_IGNOREDOT,
                          default_type)
        if filled is None:
            return None
        ent.name, ent.filetype = filled
        if is_dir:
            ent.filetype = b"DIR"
            ent.attrib |= A_DIR | A_CLOSED
            ent.size = 0
        elif is_reg:
            ent.attrib |= A_NORMAL | A_CLOSED
        elif is_link:
            ent.filetype = b"LNK"
            ent.attrib |= A_LNK | A_CLOSED
        else:
            ent.filetype = b"DEL"
            ent.attrib = A_DEL | A_CLOSED
            ent.size = 0
        return ent


def directory_rawread(ent):
    """directory_rawread(): the 32-byte entry of a raw ($ on channel 2..14) listing."""
    out = bytearray(32)
    out[0:len(ent.name)] = ent.name
    size = ent.size & U32
    out[16:20] = size.to_bytes(4, "little")
    out[20] = 0x80 if ent.hidden else 0
    out[24] = ent.attrib
    out[25:25 + len(ent.filetype)] = ent.filetype
    try:
        t = time.localtime(ent.time)
    except (OverflowError, OSError, ValueError):
        t = time.localtime(0)
    mon = t.tm_mon  # tm_mon + 1 in C
    out[28] = ((t.tm_sec % 60) | ((mon << 4) & 0xc0)) & 0xff
    out[29] = ((t.tm_min % 60) | (mon << 6)) & 0xff
    year = t.tm_year - 1980
    year -= int(year / 100) * 100  # C's % keeps the sign
    out[30] = ((year & 63) | ((t.tm_hour << 3) & 0xc0)) & 0xff
    out[31] = ((t.tm_mday & 31) | (t.tm_hour << 5)) & 0xff
    return bytes(out)


def directory_entry_cook(ent):
    """directory_entry_cook(): the 32-byte BASIC line of a $ listing, and its block count."""
    ln = ent.size >> 8
    if ent.size & 0xff:
        ln += 1
    if ln > 65535:
        ln = 65535
    out = bytearray(b"\1\1" + bytes(2) + b" " * 27 + b"\0")
    out[2] = ln & 0xff
    out[3] = ln >> 8
    n = 7
    if ln > 9:
        n -= 1
    if ln > 99:
        n -= 1
    if ln > 999:
        n -= 1
    out[n] = 0x22
    k = 0
    for k, c in enumerate(ent.name):
        out[n + 1 + k] = c
    k = len(ent.name)
    out[n + k + 1] = 0x22
    if not ent.attrib & A_CLOSED:
        out[n + 18] = 0x2a
    for i, c in enumerate(ent.filetype):
        out[n + i + 19] = c
    if (ent.attrib & (A_DELETEABLE | A_WRITEABLE)) != (A_DELETEABLE | A_WRITEABLE):
        out[n + 22] = 0x3c
    return bytes(out), ln


# --------------------------------------------------------------------------
# driver.h / vice.c: the TCP link to a VICE USB server or the Ultimate
# --------------------------------------------------------------------------

class Driver:
    """driver.h Driver: ViceDriver below (vice.c), UsbDriver (pclink_usb.py), EthDriver (pclink_eth.py)."""

    mode = M_VICE
    name = "driver"

    def initialize(self):
        raise NotImplementedError

    def getb(self, use_timeout):
        raise NotImplementedError

    def sendb(self, b):
        raise NotImplementedError

    def getbytes(self, n):
        raise NotImplementedError

    def sendbytes(self, data):
        raise NotImplementedError

    def shutdown(self):
        pass

    def where(self):
        """What the log calls the other end."""
        return self.name

    def interrupt(self):
        """Called from another thread after stop is set, to end a blocking read."""

    def flush(self):
        raise NotImplementedError

    def done(self):
        raise NotImplementedError

    def turn(self, m):
        pass

    def wait(self, ec):
        raise NotImplementedError

    def clean(self):
        raise NotImplementedError


class ViceDriver(Driver):
    """vice.c: a TCP client that carries the raw FT245 FIFO bytes.

    Mid-command reads give up after 1000 ms (refill(1000)); waiting for the
    next command has no time limit. Waiting for a command throws away whatever
    is left in the receive buffer, as ideservd does.
    """

    mode = M_VICE
    name = "VICE"

    def __init__(self, host, port=DEFAULT_PORT, log=None, stop=None):
        self.host = host
        self.port = port
        self.log = log or (lambda level, text: None)
        self.stop = stop or threading.Event()
        self.sock = None
        self.inited = False
        self.errno = DRIVER_EIO
        self.ibuf = b""
        self.ip = 0
        self.il = 0
        self.obuf = bytearray()
        self.timeout_expired = False
        self.waiting_logged = False

    def where(self):
        return "%s:%d" % (self.host, self.port)

    def interrupt(self):
        sock = self.sock  # the link thread closes it; this only wakes its read
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def initialize(self):
        self.errno = DRIVER_EIO
        self.inited = False
        try:
            sock = socket.create_connection((self.host, self.port), timeout=5)
        except OSError as exc:
            if isinstance(exc, ConnectionRefusedError):
                if not self.waiting_logged:
                    self.log(1, "PCLink: waiting for %s to show up" % self.where())
                    self.waiting_logged = True
            else:
                self.log(1, "PCLink: cannot connect to %s: %s" % (self.where(), exc))
            return 1
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError as exc:
            self.log(1, "PCLink: setting socket options failed: %s" % exc)
        sock.settimeout(None)
        self.sock = sock
        self.ibuf = b""
        self.ip = self.il = 0
        self.obuf = bytearray()
        self.waiting_logged = False
        self.log(1, "PCLink: connected to %s" % self.where())
        self.inited = True
        return 0

    def _readable(self, to_ms):
        """Waits until the socket has data; to_ms 0 waits until stopped."""
        if to_ms:
            r, _, _ = select.select([self.sock], [], [], to_ms / 1000.0)
            return bool(r)
        while not self.stop.is_set():
            r, _, _ = select.select([self.sock], [], [], 0.25)
            if r:
                return True
        return None

    def refill(self, to_ms):
        if self.errno == DRIVER_SUCCESS:
            self.ip = self.il = 0
            try:
                ready = self._readable(to_ms)
                if ready is None:
                    return DRIVER_EINTR
                if not ready:
                    self.timeout_expired = True
                    return DRIVER_EIO
                data = self.sock.recv(1024)
            except (OSError, ValueError):
                return DRIVER_EIO
            if not data:
                return DRIVER_EIO
            self.ibuf = data
            self.il = len(data)
        return self.errno

    def getb(self, use_timeout):
        if self.ip >= self.il:
            self.errno = self.refill(1000)
            if self.errno != DRIVER_SUCCESS:
                return EOF
        a = self.ibuf[self.ip]
        self.ip += 1
        return a

    def sendb(self, a):
        if len(self.obuf) >= 1024:
            self.errno = self.flush()
            if self.errno != DRIVER_SUCCESS:
                return
        self.obuf.append(a & 0xff)

    def getbytes(self, n):
        out = bytearray()
        while self.ip + (n - len(out)) > self.il:
            out += self.ibuf[self.ip:self.il]
            self.ip = self.il
            self.errno = self.refill(1000)
            if self.errno != DRIVER_SUCCESS:
                return bytes(out) + bytes(n - len(out))
        need = n - len(out)
        out += self.ibuf[self.ip:self.ip + need]
        self.ip += need
        return bytes(out)

    def sendbytes(self, data):
        self.obuf += data
        if len(self.obuf) > 1024:
            self.errno = self.flush()

    def shutdown(self):
        if self.sock is not None:
            if self.inited:
                try:
                    self.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            self.sock.close()
            self.sock = None
        self.inited = False

    def flush(self):
        if self.obuf and self.errno == DRIVER_SUCCESS:
            try:
                self.sock.sendall(bytes(self.obuf))
            except OSError as exc:
                self.log(1, "PCLink: couldn't send: %s" % exc)
                self.obuf = bytearray()
                return DRIVER_EIO
            self.obuf = bytearray()
        return self.errno

    def done(self):
        return self.errno

    def clean(self):
        result = self.timeout_expired
        self.errno = DRIVER_SUCCESS
        while True:
            self.errno = self.refill(20)
            if self.errno != DRIVER_SUCCESS:
                break
        self.timeout_expired = result
        self.ip = self.il = 0
        self.obuf = bytearray()
        return result

    def wait(self, ec):
        if not self.inited:
            return DRIVER_ENODEV
        self.errno = DRIVER_SUCCESS
        self.errno = self.refill(0)
        if self.errno != DRIVER_SUCCESS:
            i = EOF
        else:
            i = self.getb(1)
        self.timeout_expired = False
        return i if i != EOF else self.errno


# --------------------------------------------------------------------------
# ideservd.c, normal.c, compat.c: the server
# --------------------------------------------------------------------------

def _errno_of(exc):
    return exc.errno if isinstance(exc, OSError) and exc.errno else errno.EIO


class PCLinkServer:
    """The state of one PCLink link: 16 channels, the partitions, the CRC."""

    folder_titles = True  # False: blank listing headers, as ideservd sends them
    # IDEDOS's own commands beyond ideservd's (R, L, EH, R-H, G-P, T-R, W-0/1, CR),
    # links inside .hdd images, and the PC's read-only and hidden flags as the PC
    # Drive server keeps them; False answers as ideservd does
    extended = True

    def __init__(self, partitions, follow_links=False, nameconversion=NC_FORCEDOT,
                 log=None, verbose=False, images=False, image_writes=False):
        self.partitions = partitions
        self.follow_links = follow_links
        self.images = images  # .d64/.d71/.d81 and .hdd files list as folders
        self.image_writes = image_writes  # and .hdd ones can be changed (writable shares)
        self.image_cache = {}
        self.nameconversion = nameconversion
        self.log = log or (lambda level, text: None)
        self.verbose = verbose
        self.crc = Crc()
        self.buffers = [Buffer() for _ in range(16)]
        self.buffers_init()
        self.write_protect = False  # W-1: nothing on this link writes until W-0
        self.command_started = 0.0  # when the current command's first byte came

    def vlog(self, text):
        if self.verbose:
            self.log(2, "PCLink: " + text)

    # --- buffer.c buffers_* ----------------------------------------------------

    def buffers_init(self):
        for b in self.buffers:
            b.close()
            b.free()
            b.mode = CM_CLOSED
        self.buffers[15].mode = CM_ERR
        self.buffers[15].reserve(256)
        self.seterror(ER_DOS_VERSION, 0)

    def buffers_close_name(self, path):
        for b in self.buffers[:15]:
            if b.path is None or b.path != path:
                continue
            b.close()
            b.free()

    def close_all(self):
        for b in self.buffers:
            b.close()

    # --- containment and the OS calls ------------------------------------------

    def is_inside(self, part, host):
        if self.follow_links:
            return True
        try:
            real = os.path.realpath(host)
        except OSError:
            return False
        if not WINDOWS and isinstance(real, str):
            real = os.fsencode(real)
        root = part.root
        try:
            if WINDOWS:
                return os.path.normcase(os.path.commonpath([real, root])) == os.path.normcase(root)
            return os.path.commonpath([real, root]) == root
        except ValueError:
            return False

    def check_inside(self, part, host):
        if not self.is_inside(part, host):
            _fail(errno.EACCES)

    def can_write(self, part):
        """A partition takes changes: a writable share, and no W-1 on this link."""
        return part.writable and not self.write_protect

    def _locked_on_host(self, path):
        """A PC file or folder is read-only (L, or the PC's own flag) (POSIX: the
        listing doesn't look at each file's permissions)."""
        try:
            host = os.fsdecode(self._os_path(path))
            return hostattrs.host_attrs(host, os.lstat(host))[0]
        except OSError:
            return False

    def _check_folder(self, path):
        """A change in a PC folder that L locked fails with WRITE PROTECT ON, as in a
        locked folder on IDEDOS's own disk (the PC itself doesn't stop it)."""
        if self.extended and len(path.names) > 1 and \
                self._locked_on_host(HostPath(path.root, path.names[:-1])):
            _fail(errno.EROFS)

    def _check_new_name(self, path):
        """PC Drive's rule for names the C64 creates."""
        if not path.c64_last or not path.names:
            return
        name = path.names[-1]
        if name in (".", "..", b".", b".."):
            _fail(errno.EEXIST)
        if WINDOWS:
            if name[-1] in ". " or name.split(".")[0].upper().rstrip() in WINDOWS_RESERVED \
                    or any(c in '<>"|?*:\\/' or ord(c) < 32 for c in name):
                _fail(errno.EINVAL)

    def _os_path(self, path):
        host = path.host()
        return _win_long(host) if WINDOWS else host

    # --- disk images as folders ------------------------------------------------

    def is_image_name(self, name, size, host=None):
        """True when a PC file with this name and size lists as a disk image folder;
        an IDE64 .hdd also needs its CFS signature, read from host."""
        if not self.images:
            return False
        kind = image_kind(name)
        if kind == "hdd":
            return size >= 2 * cfs_image.SECTOR and host is not None and \
                cfs_image.is_cfs_file(_win_long(host) if WINDOWS else host)
        return kind is not None and cbm_image.valid_size(kind, size)

    def image_at(self, part, path):
        """The folder a path names inside a disk image, when images are folders: the
        image itself, or a folder in an IDE64 image; else None."""
        if not self.images or not path.names:
            return None
        i = len(path.names)
        while i and _is_member(path.names[i - 1]):
            i -= 1
        if not i:
            return None
        folder = self._image_file(part, HostPath(path.root, path.names[:i]))
        for member in path.names[i:]:
            if folder is None or not hasattr(folder, "child"):
                return None
            folder = folder.child(member.index)
        return folder

    def _image_file(self, part, path):
        """The image a PC file is, as a folder: a cbm_image.Image, or the top of a
        CFS image; None when it is no image."""
        kind = image_kind(path.names[-1])
        if kind is None:
            return None
        host = self._os_path(path)
        try:
            st = os.stat(host)
        except OSError:
            return None
        if not stat_mod.S_ISREG(st.st_mode) or \
                not self.is_image_name(path.names[-1], st.st_size, path.host()):
            return None
        self.check_inside(part, path.host())
        key = path.host()
        stamp = (st.st_mtime_ns, st.st_size)
        cached = self.image_cache.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        try:
            if kind == "hdd":
                image = _shared_cfs(host).root()
            else:
                with open(host, "rb") as f:
                    image = cbm_image.Image(f.read(st.st_size), kind)
        except (OSError, cbm_image.ImageError, cfs_image.CfsError):
            _fail(errno.EIO)
        if len(self.image_cache) >= 8:
            self.image_cache.pop(next(iter(self.image_cache)))
        self.image_cache[key] = (stamp, image)
        return image

    def _in_image(self, part, path):
        """True when a path is a file inside a disk image, or a new name in one."""
        if not self.images or not path.names:
            return False
        if _is_member(path.names[-1]):
            return True
        return self.image_at(part, HostPath(path.root, path.names[:-1])) is not None

    def _open_member(self, part, path):
        image = self.image_at(part, HostPath(path.root, path.names[:-1]))
        if image is None:
            _fail(errno.ENOENT)
        if not isinstance(image, cbm_image.Image):
            index = getattr(path.names[-1], "index", None)
            if image.child(index) is not None:
                _fail(errno.EISDIR)
            try:
                return CfsImageFile(image.open(index))
            except cfs_image.CfsError:
                pass
            try:  # ",J" or ",LNK": a link's own path
                return ImageFile(image.read_link(index))
            except (cfs_image.CfsError, AttributeError):
                _fail(errno.ENOENT)
        for e in image.entries():
            if e.index == path.names[-1].index:
                return ImageFile(image.read_file(e))
        _fail(errno.ENOENT)

    def _cfs_folder(self, part, path):
        """The CFS folder a change inside a disk image goes to (path names the
        member), or EROFS when the image can't be changed: writes into images off,
        a .d64/.d71/.d81, or the list of partitions of a .hdd."""
        if not self.can_write(part) or not self.image_writes:
            _fail(errno.EROFS)
        folder = self.image_at(part, HostPath(path.root, path.names[:-1]))
        if folder is None:
            _fail(errno.ENOENT)
        if not isinstance(folder, cfs_image.Folder):
            _fail(errno.EROFS)
        return folder

    def _open_member_write(self, part, path, flags):
        folder = self._cfs_folder(part, path)
        member = path.names[-1]
        index = getattr(member, "index", None)
        if index is None:
            if not flags & os.O_CREAT or not hasattr(member, "c64name"):
                _fail(errno.ENOENT)
            if member.c64type == b"LNK":  # ",J,W": a new link
                return CfsLinkFile(folder, member.c64name, False)
            f = _cfs_change(folder.image, folder.create, member.c64name, member.c64type)
        else:
            if flags & os.O_EXCL:
                _fail(errno.EEXIST)
            e = folder._find(index)
            if e is not None and e.ftype == cfs_image.FTYPE_LNK:  # "@:NAME,J,W"
                return CfsLinkFile(folder, e.name, True)
            f = _cfs_change(folder.image, folder.open_write, index, bool(flags & os.O_TRUNC))
        return CfsImageFile(f)

    def fs_open(self, part, path, flags):
        """utf8_open(): opens a file; flags as for os.open.

        A file inside a disk image comes back as an ImageFile, not a descriptor.
        """
        writing = flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)
        if writing and not self.can_write(part):
            _fail(errno.EROFS)
        if self._in_image(part, path):
            if writing:
                return self._open_member_write(part, path, flags)
            return self._open_member(part, path)
        if writing:
            self._check_folder(path)
        if flags & os.O_CREAT:
            self._check_new_name(path)
        self.check_inside(part, path.host())
        host = self._os_path(path)
        if not WINDOWS:
            return os.open(host, flags, 0o666)
        rdwr = flags & (os.O_WRONLY | os.O_RDWR)
        if rdwr == os.O_RDWR:
            acc = 0x80000000 | 0x40000000
        elif rdwr == os.O_WRONLY:
            acc = 0x40000000
        else:
            acc = 0x80000000
        if flags & (os.O_CREAT | os.O_EXCL) == os.O_CREAT | os.O_EXCL:
            disp = 1   # CREATE_NEW
        elif flags & (os.O_CREAT | os.O_TRUNC) == os.O_CREAT | os.O_TRUNC:
            disp = 2   # CREATE_ALWAYS
        else:
            disp = 3   # OPEN_EXISTING
        h = _CreateFileW(host, acc, 1 | 2 | 4, None, disp, 0x80, None)
        if h is None or h == _INVALID_HANDLE:
            _fail(_WIN_ERRNO.get(ctypes.get_last_error(), errno.ENOSYS))
        try:
            return msvcrt.open_osfhandle(h, flags & (os.O_WRONLY | os.O_RDWR) | os.O_BINARY)
        except OSError:
            _CloseHandle(h)
            raise

    def fs_mkdir(self, part, path):
        if not self.can_write(part):
            _fail(errno.EROFS)
        if self._in_image(part, path):
            folder = self._cfs_folder(part, path)
            member = path.names[-1]
            if getattr(member, "index", None) is not None or not hasattr(member, "c64name"):
                _fail(errno.EEXIST)
            _cfs_change(folder.image, folder.mkdir, member.c64name)
            return
        self._check_new_name(path)
        self.check_inside(part, path.host())
        self._check_folder(path)
        os.mkdir(self._os_path(path))

    def _change_member(self, part, path, how):
        folder = self._cfs_folder(part, path)
        index = getattr(path.names[-1], "index", None)
        if index is None:
            _fail(errno.ENOENT)
        _cfs_change(folder.image, how, folder, index)

    def fs_rmdir(self, part, path):
        if not self.can_write(part):
            _fail(errno.EROFS)
        if self._in_image(part, path):
            self._change_member(part, path, cfs_image.Folder.rmdir)
            return
        if self.image_at(part, path) is not None:
            _fail(errno.ENOTDIR)  # RD never removes a disk image
        self.check_inside(part, path.host())
        self._check_folder(path)
        os.rmdir(self._os_path(path))

    def fs_unlink(self, part, path):
        if not self.can_write(part):
            _fail(errno.EROFS)
        if self._in_image(part, path):
            self._change_member(part, path, cfs_image.Folder.delete)
            return
        self.check_inside(part, path.host())
        self._check_folder(path)
        os.unlink(self._os_path(path))

    def directory_check(self, part, path):
        """directory_check(): 0 when the folder can be listed, else the errno."""
        try:
            Directory(self, part, path, self.nameconversion, 0).close()
        except OSError as exc:
            return _errno_of(exc)
        return 0

    def open_dir(self, part, path, mode):
        return Directory(self, part, path, self.nameconversion, mode)

    # --- ideservd.c ------------------------------------------------------------

    def seterror(self, c, i1):
        buffer = self.buffers[15]
        if c == ER_READ_ERROR:
            msg = b"READ ERROR" if i1 == 0 else b"CRC ERROR"
            i1 = 0
        else:
            msg = _MESSAGES.get(c, b"UNKNOWN ERROR")
        text = b"%02d, %s,%03d,000,000,000" % (c, msg, i1 & U32)
        buffer.reserve(len(text))
        buffer.data[:len(text)] = text
        buffer.size = len(text)
        buffer.pointer = 0

    @staticmethod
    def errnotostatus(i):
        if i == 0:
            return ER_OK
        if i in (errno.EISDIR, errno.ENOTDIR):
            return ER_FILE_TYPE_MISMATCH
        if i == errno.ENOENT:
            return ER_FILE_NOT_FOUND
        if i == errno.EEXIST:
            return ER_FILE_EXISTS
        if i in (errno.EPERM, errno.EACCES):
            return ER_ACCESS_DENIED
        if i == errno.ENOTEMPTY:
            return ER_FILES_SCRATCHED
        if i == errno.ENOSPC:
            return ER_PARTITION_FULL
        if i == errno.EROFS:
            return ER_WRITE_PROTECT_ON
        if i == errno.EIO:
            return ER_READ_ERROR
        return ER_UNKNOWN_ERROR

    def errnotochannel15(self, i):
        c = self.errnotostatus(i)
        self.seterror(c, i if c == ER_UNKNOWN_ERROR else 0)
        return c

    @staticmethod
    def find_entry(directory, wanted):
        """The folder entry a C64 name selects: (PC name, entry), or (None, None).

        wanted(ent, match) says whether an entry fits, with match = matchname.
        ideservd stops there: the C64 has to type a name's capitals as shifted
        letters, so on the C64's capital-letter screen GAMES never finds a PC
        folder named Games. Here, when no entry fits exactly, the first that
        fits with the case of letters ignored is taken instead. Inside a disk
        image names stay exact, as IDEDOS has them.
        """
        nocase = directory.image is None
        fallback = (None, None)
        while True:
            ent = directory.read()
            if ent is None:
                return fallback
            if wanted(ent, matchname):
                return directory.filename, ent
            if nocase and fallback[0] is None and wanted(ent, matchname_nocase):
                fallback = (directory.filename, ent)

    # --- path.c resolv_part / resolv_path ---------------------------------------

    def resolv_part(self, s, cd):
        """Returns (rest, path, partition), or None when the partition doesn't exist."""
        s = _cstr(s)
        partition = 0
        fel = 0
        if b":" in s or (cd and b"/" in s):
            while (_at(s, fel) ^ 0x30) < 10:
                partition = partition * 10 + (s[fel] ^ 0x30)
                fel += 1
            while _at(s, fel) and s[fel] not in b"/:":
                fel += 1
            fel += 1
        p = self.partitions.get(partition)
        if p is None:
            return None
        outpath = p.path()
        if _at(s, fel) == 0x2f:
            outpath.path_root()
        return s[fel:], outpath, p

    def resolv_path(self, s, outpath, part):
        """Walks the folders of a path; returns the name that is left, or None."""
        fel = 0
        while True:
            if _at(s, fel) in (0x2f, 0x3a):
                fel += 1
                continue
            fel2 = fel
            if _at(s, fel) != 0:
                while _at(s, fel2) != 0 and s[fel2] not in b"/:":
                    fel2 += 1
            if _at(s, fel2) == 0:
                return s[fel:]
            if s[fel] == 0x2e:
                if fel2 == fel + 1:
                    fel += 2
                    continue
                if _at(s, fel + 1) == 0x2e and fel2 == fel + 2:
                    outpath.path_parent()
                    fel += 3
                    continue
            try:
                directory = self.open_dir(part, outpath, 0)
            except OSError as exc:
                self.errnotochannel15(_errno_of(exc))
                self.log(1, "PCLink: couldn't open the folder %s: %s" % (outpath, exc))
                return None
            name = convertfilename(s[fel:], 0)[0]
            filename, _ = self.find_entry(directory, lambda ent, match: (
                (ent.attrib & (A_DIR | A_CLOSED)) == (A_CLOSED | A_DIR) and match(ent.name, name)))
            directory.close()
            if filename is None:
                if not self.follow_link_folder(part, outpath, name):
                    return None
                fel = fel2
                continue
            outpath.append(filename)
            fel = fel2

    # --- ideservd.c commands ---------------------------------------------------

    def do_chdir(self, cmd):
        colon = b":" in cmd
        if not colon:
            if cmd == b"_":
                cmd = b":_"
                colon = True
            elif b"/" not in cmd:
                return ER_SYNTAX_ERROR
        res = self.resolv_part(cmd, True)
        if res is None:
            self.vlog("change folder: partition not found")
            return ER_DRIVE_NOT_READY
        outname, outpath, outpart = res
        outname = self.resolv_path(outname, outpath, outpart)
        found = False
        if outname is not None:
            name = convertfilename(outname, 0x2c)[0]
            if (colon and name == b"_") or name == b"..":
                outpath.path_parent()
                found = True
            elif name == b"" or name == b".":
                found = True
            else:
                try:
                    directory = self.open_dir(outpart, outpath, 0)
                except OSError as exc:
                    return self.errnotostatus(_errno_of(exc))
                filename, _ = self.find_entry(directory, lambda ent, match: (
                    (ent.attrib & A_ANY) == A_DIR and match(ent.name, name)))
                directory.close()
                if filename is not None:
                    outpath.append(filename)
                    found = True
                elif self.follow_link_folder(outpart, outpath, name):
                    found = True
                if found:
                    err = self.directory_check(outpart, outpath)
                    if err:
                        return self.errnotostatus(err)
        if not found:
            return ER_PATH_NOT_FOUND
        outpart.set_path(outpath)
        self.log(1, "PCLink: change folder to %s" % outpath.shown(self.partitions))
        return ER_OK

    def do_mkdir(self, cmd):
        if b":" not in cmd:
            return ER_SYNTAX_ERROR
        res = self.resolv_part(cmd, False)
        if res is None:
            return ER_DRIVE_NOT_READY
        outname, outpath, outpart = res
        outname = self.resolv_path(outname, outpath, outpart)
        if outname is None:
            return ER_PATH_NOT_FOUND
        name = convertfilename(outname, 0x2c)[0]
        if not name:
            return ER_MISSING_FILENAME
        try:
            directory = self.open_dir(outpart, outpath, 0)
        except OSError as exc:
            return self.errnotostatus(_errno_of(exc))
        found = False
        while True:
            ent = directory.read()
            if ent is None:
                break
            if (ent.attrib & A_ANY) != A_DIR:
                continue
            if not matchname(ent.name, name):
                continue
            found = True
            break
        in_image = directory.image is not None
        directory.close()
        if found:
            return ER_FILE_EXISTS
        if in_image:  # a folder inside an IDE64 .hdd: CFS names, as C64 bytes
            if cfs_image.file_name_type(name, b"PRG") is None:
                return ER_INVALID_FILENAME
            outpath.append(_new_member(name, b"DIR"))
            try:
                self.fs_mkdir(outpart, outpath)
            except OSError as exc:
                return self.errnotostatus(_errno_of(exc))
            self.log(1, "PCLink: made folder %s" % outpath.shown(self.partitions))
            return ER_OK
        lname = convertc64name(name, None, self.nameconversion)
        outpath.appendc64(lname)
        if invalid_c64name(lname):
            return ER_INVALID_FILENAME
        try:
            self.fs_mkdir(outpart, outpath)
        except OSError as exc:
            return self.errnotostatus(_errno_of(exc))
        self.log(1, "PCLink: made folder %s" % outpath.shown(self.partitions))
        return ER_OK

    def do_scratch(self, cmd, smode):
        """RD (smode 1) and S (smode 0); returns (status, number of entries)."""
        status = ER_FILES_SCRATCHED
        found = 0
        if b":" not in cmd:
            return ER_SYNTAX_ERROR, 0
        res = self.resolv_part(cmd, False)
        if res is None:
            return ER_DRIVE_NOT_READY, 0
        outname, outpath, outpart = res
        outname = self.resolv_path(outname, outpath, outpart)
        if outname is None:
            return ER_PATH_NOT_FOUND, 0
        # S:A,B scratches both (IDEDOS); ideservd takes the first name only
        wanted = []
        for part_name in (outname.split(b",") if self.extended and not smode else [outname]):
            name, typ, _ = convertfilename(part_name, 0x3d, b"*")
            if name:
                wanted.append((name, typ))
        if not wanted:
            return ER_MISSING_FILENAME, 0
        for name, typ in wanted:
            status, found = self._scratch_one(outpart, outpath, name, typ, smode, status, found)
        return status, (found if status == ER_FILES_SCRATCHED else 0)

    def _scratch_one(self, outpart, outpath, name, typ, smode, status, found):
        """do_scratch() for one name: (status, number of entries so far)."""
        try:
            directory = self.open_dir(outpart, outpath, 0)
        except OSError as exc:
            return self.errnotostatus(_errno_of(exc)), found
        while True:
            ent = directory.read()
            if ent is None:
                break
            if smode:
                if (ent.attrib & (A_ANY | A_CLOSED)) != (A_DIR | A_CLOSED):
                    continue
            elif (ent.attrib & A_ANY) == A_DIR:
                continue
            if not ent.attrib & A_DELETEABLE:
                continue
            if not matchname(ent.name, name):
                continue
            if not smode and not matchname(ent.filetype, typ):
                continue
            path = directory.full_path()
            if self.extended and not WINDOWS and directory.image is None and \
                    self._locked_on_host(path):
                continue  # a read-only (locked) file stays, as on IDEDOS's own disks
            found += 1
            failed = ""
            try:
                if smode:
                    self.fs_rmdir(outpart, path)
                else:
                    self.buffers_close_name(path.host())
                    self.fs_unlink(outpart, path)
            except OSError as exc:
                status = self.errnotostatus(_errno_of(exc))
                failed = " failed: %s" % (exc.strerror or exc)
                if self.extended and status == ER_FILES_SCRATCHED:
                    found -= 1  # a folder not empty: IDEDOS counts it as not removed
            self.log(1, "PCLink: %s %s%s" % ("removed folder" if smode else "scratched",
                                             path.shown(self.partitions), failed))
        directory.close()
        return status, found

    # --- IDEDOS's own commands (extended) ---------------------------------------

    def answer(self, data):
        """Data for the command channel to read instead of a status (G-P, T-R),
        as M-R gives it."""
        buffer = self.buffers[15]
        buffer.reserve(len(data))
        buffer.data[:len(data)] = data
        buffer.size = len(data)
        buffer.pointer = 0

    def partition_info(self, n):
        """G-P: the partition table entry IDEDOS gives (guide table 27): 1 (a
        partition is there), 0, its number, its name in 16 bytes (the share's, where
        IDEDOS leaves it blank), 8 zero bytes, then the size 65535 as $00 $FF $FF."""
        p = self.partitions.get(n)
        if p is None:
            return bytes(3) + b" " * 16 + bytes(8) + b"\x00\xff\xff"
        return bytes((1, 0, p.nr)) + p.name[:16].ljust(16, b" ") + bytes(8) + b"\x00\xff\xff"

    def _target(self, s):
        """[partition][/path/]:name of L, EH and R: (status, name, folder, partition)."""
        if b":" not in s:
            return ER_MISSING_FILENAME, None, None, None
        res = self.resolv_part(s, False)
        if res is None:
            return ER_DRIVE_NOT_READY, None, None, None
        rest, path, part = res
        rest = self.resolv_path(rest, path, part)
        if rest is None:
            return ER_PATH_NOT_FOUND, None, None, None
        return None, rest, path, part

    def _entry(self, part, path, name, typ):
        """The closed file, folder or link a C64 name and type select in a folder:
        (PC name, entry, the folder's disk image or None); (None, None, image) when
        there is none."""
        directory = self.open_dir(part, path, 0)
        try:
            filename, ent = self.find_entry(directory, lambda ent, match: (
                ent.attrib & A_CLOSED and (ent.attrib & A_ANY) != A_DEL
                and match(ent.name, name) and match(ent.filetype, typ)))
            return filename, ent, directory.image
        finally:
            directory.close()

    @staticmethod
    def cfs_status(exc):
        """The status for a failed change inside a CFS image, as IDEDOS answers."""
        return {errno.EEXIST: ER_FILE_EXISTS, errno.ENOENT: ER_FILE_NOT_FOUND,
                errno.EROFS: ER_WRITE_PROTECT_ON, errno.EACCES: ER_WRITE_PROTECT_ON,
                errno.EINVAL: ER_INVALID_FILENAME, errno.ELOOP: ER_PATH_NOT_FOUND,
                errno.EXDEV: ER_PATH_NOT_FOUND, errno.ENOSPC: ER_PARTITION_FULL,
                errno.ENOTDIR: ER_FILE_TYPE_MISMATCH,
                errno.EISDIR: ER_FILE_TYPE_MISMATCH}.get(_errno_of(exc), ER_WRITE_ERROR)

    def do_flag(self, s, hide):
        """L (hide False: toggles locked) and EH (toggles hidden) on one entry. In a
        .hdd the entry's own flags; on the PC the read-only and hidden flags the PC
        Drive server uses too (hostattrs)."""
        status, rest, path, part = self._target(s)
        if status is not None:
            return status
        name, typ, _ = convertfilename(rest, 0x2c, b"*")
        if not name:
            return ER_MISSING_FILENAME
        try:
            filename, ent, image = self._entry(part, path, name, typ)
        except OSError as exc:
            return self.errnotostatus(_errno_of(exc))
        if filename is None:
            return ER_FILE_NOT_FOUND
        if not self.can_write(part):
            return ER_WRITE_PROTECT_ON
        target = path.copy()
        target.append(filename)
        what = "hidden flag" if hide else "lock"
        if image is not None:
            if not isinstance(image, cfs_image.Folder) or not self.image_writes:
                return ER_WRITE_PROTECT_ON
            try:
                _cfs_change(image.image, image.toggle_hidden if hide else image.toggle_lock,
                            filename.index)
            except OSError as exc:
                return self.cfs_status(exc)
        else:
            try:
                self.check_inside(part, target.host())
                host = os.fsdecode(self._os_path(target))
                read_only, hidden = hostattrs.host_attrs(host, os.stat(host))
                if hide:
                    hostattrs.set_host_attrs(host, hidden=not hidden)
                else:
                    hostattrs.set_host_attrs(host, read_only=not read_only)
            except OSError as exc:
                return self.errnotostatus(_errno_of(exc))
        self.log(1, "PCLink: toggled the %s of %s" % (what, target.shown(self.partitions)))
        return ER_OK

    def do_rename(self, s):
        """R[partition][/path/]:new[,type]=[/path/:]old[,type]: renames, or moves
        into another folder of the same partition; only a file changes its type.
        Inside a .hdd as IDEDOS does it (cfs_image Folder.rename); on the PC a
        rename of the PC file or folder, which keeps its flags."""
        if b"=" not in s:
            return ER_SYNTAX_ERROR
        left, right = s.split(b"=", 1)
        status, newname_s, dest, part = self._target(left)
        if status is not None:
            return status
        newname, newtyp, _ = convertfilename(newname_s, 0x2c, b"*")
        if not newname:
            return ER_MISSING_FILENAME
        typed = newtyp != b"*"
        if any(c in b"*?" for c in newname) or (typed and newtyp not in (
                b"DIR", b"LNK", b"REL", b"DEL") and cfs_image.file_name_type(b"X", newtyp) is None):
            return ER_INVALID_FILENAME
        # the old name: the same partition, from its current folder
        if b":" in right:
            res = self.resolv_part(right, False)
            if res is None:
                return ER_DRIVE_NOT_READY
            right, src, srcpart = res
            if srcpart is not part:
                return ER_PATH_NOT_FOUND  # IDEDOS: no moves between partitions
        else:
            src = part.path()
        oldname_s = self.resolv_path(right, src, part)
        if oldname_s is None:
            return ER_PATH_NOT_FOUND
        oldname, oldtyp, _ = convertfilename(oldname_s, 0x2c, b"*")
        if not oldname:
            return ER_MISSING_FILENAME
        try:
            filename, ent, image = self._entry(part, src, oldname, oldtyp)
        except OSError as exc:
            return self.errnotostatus(_errno_of(exc))
        if filename is None:
            return ER_FILE_NOT_FOUND
        kind = ent.attrib & A_ANY
        if typed and newtyp != ent.filetype and (kind != A_NORMAL or newtyp in (
                b"DIR", b"LNK", b"REL", b"DEL")):
            return ER_FILE_TYPE_MISMATCH
        if not self.can_write(part):
            return ER_WRITE_PROTECT_ON
        old = src.copy()
        old.append(filename)
        dest_image = self.image_at(part, dest)
        if image is not None or dest_image is not None:
            if not (isinstance(image, cfs_image.Folder) and isinstance(dest_image, cfs_image.Folder)
                    and image.image is dest_image.image):
                return ER_PATH_NOT_FOUND  # another disk, or between a disk and the PC
            if not self.image_writes:
                return ER_WRITE_PROTECT_ON
            try:
                _cfs_change(image.image, image.rename, filename.index, dest_image, newname,
                            newtyp if typed else None)
            except OSError as exc:
                return self.cfs_status(exc)
            self.log(1, "PCLink: renamed %s to %s" % (
                old.shown(self.partitions),
                HostPath(dest.root, dest.names + [_member_name(newname, None)]).shown(
                    self.partitions)))
            return ER_OK
        return self._rename_host(part, old, ent, dest, newname, newtyp if typed else ent.filetype)

    def _rename_host(self, part, old, ent, dest, name, typ):
        """R on the PC: the PC name follows the C64 name as a new file's would; a
        disk image keeps its extension. The flags go along (hostattrs)."""
        kind = ent.attrib & A_ANY
        old_host = os.fsdecode(self._os_path(old))
        image_file = kind == A_DIR and os.path.isfile(old_host)
        lname = convertc64name(name, None if kind == A_DIR else typ, self.nameconversion)
        if invalid_c64name(lname):
            return ER_INVALID_FILENAME
        new = dest.copy()
        new.appendc64(lname)
        if image_file:
            ext = os.path.splitext(old.names[-1])[1]
            last = new.names[-1]
            if not os.path.splitext(last)[1].lower() == (ext.lower() if isinstance(ext, str)
                                                          else ext.lower()):
                new.names[-1] = last + ext
        try:
            self._check_new_name(new)
            self._check_folder(old)
            self._check_folder(new)
            self.check_inside(part, old.host())
            self.check_inside(part, os.path.dirname(new.host()))
            # the C64 name and type must be free in the folder (an existing PC name too)
            other, _, _ = self._entry(part, dest, name, b"DIR" if kind == A_DIR else typ)
            new_host = os.fsdecode(self._os_path(new))
            same = os.path.normcase(os.path.abspath(new_host)) == \
                os.path.normcase(os.path.abspath(old_host))
            if (other is not None and not same and not (
                    dest.names == old.names[:-1] and other == old.names[-1])) or \
                    (os.path.lexists(new_host) and not same):
                return ER_FILE_EXISTS
            if kind == A_DIR and not image_file and os.path.normcase(new_host).startswith(
                    os.path.normcase(old_host.rstrip("\\/")) + os.sep):
                return ER_PATH_NOT_FOUND  # a folder into itself
            os.rename(old_host, new_host)
        except OSError as exc:
            return self.errnotostatus(_errno_of(exc))
        hostattrs.sidecar_move(os.path.dirname(old_host), os.path.basename(old_host),
                               os.path.dirname(new_host), os.path.basename(new_host))
        self.log(1, "PCLink: renamed %s to %s" % (old.shown(self.partitions),
                                                 new.shown(self.partitions)))
        return ER_OK

    def do_header(self, s):
        """R-H[partition][/path/]:header: a folder's header inside a .hdd (the PC's
        folders have none: UNKNOWN COMMAND there)."""
        if b":" not in s:
            return ER_MISSING_FILENAME
        res = self.resolv_part(s, False)
        if res is None:
            return ER_DRIVE_NOT_READY
        rest, path, part = res
        header = self.resolv_path(rest, path, part)
        if header is None:
            return ER_PATH_NOT_FOUND
        folder = self.image_at(part, path)
        if folder is None:
            return ER_UNKNOWN_COMMAND
        if not isinstance(folder, cfs_image.Folder) or not self.image_writes or \
                not self.can_write(part):
            return ER_WRITE_PROTECT_ON
        try:
            _cfs_change(folder.image, folder.set_header, header)
        except OSError as exc:
            return self.cfs_status(exc)
        self.log(1, "PCLink: header of %s set" % path.shown(self.partitions))
        return ER_OK

    def do_change_root(self, s):
        """CR[partition]:path (or CR: the current folder): a folder inside a .hdd
        becomes the partition's root until the server restarts; IDEDOS has CR only
        on CFS disks, so on the PC's folders it is an UNKNOWN COMMAND."""
        if s:
            res = self.resolv_part(s if (b":" in s or s[:1] == b"/") else b":" + s, True)
            if res is None:
                return ER_DRIVE_NOT_READY
            part = res[2]
        else:
            part = self.partitions.get(0)
            if part is None:
                return ER_DRIVE_NOT_READY
        before = list(part.names)
        if s:
            log = self.log
            self.log = lambda level, text: None  # CR logs its own line
            try:
                status = self.do_chdir(s if (b":" in s or s[:1] == b"/") else b":" + s)
            finally:
                self.log = log
            if status != ER_OK:
                return status
        folder = self.image_at(part, part.path())
        if not isinstance(folder, cfs_image.Folder):
            part.names = before
            return ER_UNKNOWN_COMMAND
        part.top = len(part.names)
        self.log(1, "PCLink: the root of partition %d is now %s" % (
            part.nr, part.path().shown(self.partitions)))
        return ER_OK

    # --- links inside IDE64 .hdd images (extended) -------------------------------

    def link_target(self, part, folder_path, name):
        """When a .hdd folder holds a link called name: (folder, rest), where its
        path leads, for resolv_path and convertfilename to finish; False when the
        path can't be followed; None when there is no such link."""
        if not self.extended:
            return None
        folder = self.image_at(part, folder_path)
        if not isinstance(folder, cfs_image.Folder):
            return None
        for e in folder.entries():
            if e.ftype == cfs_image.FTYPE_LNK and e.closed and e.name == name:
                break
        else:
            return None
        try:
            text = _cstr(folder.read_link(e.index))
        except (OSError, cfs_image.CfsError):
            return False
        # [partition]//path/:name or a path from the link's own folder; the
        # partition is the disk's own, so only the root of this one is reached
        i = 0
        while i < len(text) and 0x30 <= text[i] <= 0x39:
            i += 1
        if i and _at(text, i) in (0x2f, 0x3a):
            text = text[i:]
        path = folder_path.copy()
        if text[:1] == b"/":
            k = len(path.names)
            while k and _is_member(path.names[k - 1]):
                k -= 1
            del path.names[k:]  # the image file itself
            top = self.image_at(part, path)
            if isinstance(top, cfs_image.PartitionList):
                member = [n for n in folder_path.names[k:k + 1]]
                path.names += member
        rest = self.resolv_path(text, path, part)
        if rest is None:
            return False
        return path, rest

    def follow_link_folder(self, part, path, name):
        """A link that names a folder, for CD and the folders of a path: path is
        moved to the folder it leads to (True), or left as it was (False)."""
        here = path.copy()
        for _ in range(LINK_DEPTH):
            target = self.link_target(part, here, name)
            if not target:
                return False
            here, rest = target
            name = convertfilename(rest, 0x2c)[0]
            if not name:
                break
            try:
                directory = self.open_dir(part, here, 0)
            except OSError:
                return False
            filename, _ = self.find_entry(directory, lambda ent, match: (
                (ent.attrib & A_ANY) == A_DIR and match(ent.name, name)))
            directory.close()
            if filename is not None:
                here.append(filename)
                break
        else:
            return False
        path.names[:] = here.names
        return True

    def change_partition(self, partition):
        self.vlog("change to partition %d" % partition)
        if self.partitions.get(partition) is None:
            return ER_SELECTED_PARTITION_ILLEGAL
        self.partitions.current = partition
        return ER_PARTITION_SELECTED

    def commandchannel(self, s):
        """Runs a command-channel command; s is the command as received."""
        if s:
            self.vlog("command %r" % bytes(s))
        length = len(s)
        s = bytes(s) + bytes(8)
        status = ER_UNKNOWN_COMMAND
        nr = 0
        c0, c1 = s[0], s[1]
        if c0 == 0x43 and c1 == 0x44:            # CD
            status = self.do_chdir(_cstr(s[2:]))
        elif c0 == 0x4d and c1 == 0x44:          # MD
            status = self.do_mkdir(_cstr(s[2:]))
        elif c0 == 0x52 and c1 == 0x44:          # RD
            status, nr = self.do_scratch(_cstr(s[2:]), 1)
        elif c0 == 0x53 and c1 != 0x2d:          # S
            status, nr = self.do_scratch(_cstr(s[1:]), 0)
        elif self.extended and c0 == 0x52 and c1 == 0x2d and s[2] == 0x48:   # R-H
            status = self.do_header(_cstr(s[3:]))
        elif self.extended and c0 == 0x52:       # R
            status = self.do_rename(_cstr(s[1:]))
        elif self.extended and c0 == 0x4c:       # L
            status = self.do_flag(_cstr(s[1:]), False)
        elif self.extended and c0 == 0x45 and c1 == 0x48:   # EH
            status = self.do_flag(_cstr(s[2:]), True)
        elif self.extended and s[:3] == b"G-P":
            return self.answer(self.partition_info(s[3] if length > 3 else 0))
        elif self.extended and s[:3] == b"T-R" and s[3] in b"ABD":
            return self.answer(clock_text(s[3], time.localtime()))
        elif self.extended and s[:2] == b"W-" and s[2] in b"01":
            self.write_protect = s[2] == 0x31
            self.log(1, "PCLink: write protect %s" % ("on" if self.write_protect else "off"))
            status = ER_OK
        elif self.extended and c0 == 0x43 and c1 == 0x52:   # CR
            status = self.do_change_root(_cstr(s[2:]))
        elif c0 == 0x43 and c1 == 0xd0:          # C shift-P, binary partition number
            part = s[2]
            if part == 0:
                part = self.partitions.current
            status = self.change_partition(part)
            nr = part
        elif c0 == 0x43 and c1 == 0x50:          # CP
            part = 0
            i = 2
            if not s[2]:
                part = self.partitions.current
            else:
                while (s[i] ^ 0x30) < 10:
                    part = (part * 10 + (s[i] ^ 0x30)) & U32
                    i += 1
            status = self.change_partition(part)
            nr = part
        elif c0 == 0x55 and ((c1 & 0x0f) == 9 or (c1 & 0x0f) == 10):
            self.vlog("identify device")
            status = ER_DOS_VERSION
        elif c0 == 0x49:                         # I
            status = ER_OK
        elif c0 == 0x56:                         # V
            status = ER_OK
        elif c0 == 0x4d and c1 == 0x2d and s[2] == 0x52:   # M-R
            buffer = self.buffers[15]
            j = min(s[5], 50)
            k = s[3]
            buffer.reserve(j)
            for i in range(j):
                buffer.data[i] = b"IDE64 CARTRIDGE "[k & 15]
                k += 1
            buffer.size = j
            buffer.pointer = 0
            return
        elif c0 == 0:
            return
        self.seterror(status, nr)

    # --- normal.c --------------------------------------------------------------

    def send_trailer(self, d, usecrc):
        if d.mode != M_ETHERNET:
            if usecrc:
                d.sendb(self.crc.get())
            d.sendb(0x5a)
        return 1 if d.flush() != DRIVER_SUCCESS else 0

    def frame_error(self, what):
        self.seterror(ER_FRAME_ERROR, 1)
        self.log(1, "PCLink: %s: frame error" % what)
        return 1

    def crc_error(self, what):
        self.seterror(ER_CRC_ERROR, 1)
        self.log(1, "PCLink: %s: CRC error" % what)
        return 1

    def _read_command(self, d, usecrc):
        """The channel byte and the NUL terminated name of an open or status frame."""
        r = d.getb(1)
        if usecrc:
            self.crc.add_byte(r)
        channel_byte = r
        cmd = bytearray()
        r = 0
        while len(cmd) < 255:
            r = d.getb(0)
            if r == EOF:
                break
            if r == 0:
                break
            cmd.append(r)
        return channel_byte, bytes(cmd), r

    def _check_frame(self, d, usecrc, cmd, r, what):
        """The frame byte (and CRC) after an open or status name; 0 when fine."""
        if usecrc:
            buf = d.getbytes(2)
        else:
            buf = bytes((0, d.getb(0) & 0xff))
        if d.done() != DRIVER_SUCCESS:
            return 1
        if buf[1] != 0x5a or r != 0:
            return self.frame_error(what)
        if usecrc:
            self.crc.add_block(cmd + b"\0")
            self.crc.add_byte(buf[0])
            if self.crc.get():
                return self.crc_error(what)
        return 0

    def _check_end(self, d, usecrc, cmd, r, what):
        """_check_frame(), except over ethernet: no frame byte or CRC there."""
        if d.mode == M_ETHERNET:
            return 1 if d.done() != DRIVER_SUCCESS else 0
        return self._check_frame(d, usecrc, cmd, r, what)

    def statuserror(self, d, flags):
        usecrc = flags & FLAG_USE_CRC
        _, cmd, r = self._read_command(d, usecrc)
        if self._check_end(d, usecrc, cmd, r, "Status"):
            return 1
        self.commandchannel(cmd)
        buffer = self.buffers[15]
        fp = min(buffer.size, 255)
        data = buffer.chunk(0, fp)
        d.sendb(fp)
        if d.mode == M_ETHERNET:
            d.sendb(fp)
        d.sendbytes(data)
        if usecrc:
            self.crc.first(fp)
            self.crc.add_block(data)
        return self.send_trailer(d, usecrc)

    def _open_dir_listing(self, channel, cmd, compat):
        """The $ part of openfile() and openfile_compat(); returns the status."""
        buffer = self.buffers[channel]
        cmd = bytearray(cmd + bytes(4))
        buffer.mode = CM_DIR
        buffer.size = buffer.pointer = 0
        buffer.data = bytearray()
        partition = 0
        partitionlist = False
        outname = None
        outpart = None
        outpath = None
        if 0x30 <= cmd[1] <= 0x39:
            p = 1
            while 0x30 <= cmd[p] <= 0x39:
                partition = partition * 10 + cmd[p] - 0x30
                p += 1
            if cmd[p] == 0:
                cmd[1] = 0
            else:
                partition = 0

        def partnf():
            self.vlog("open #%d: partition not found" % channel)
            if compat:
                self.seterror(ER_DRIVE_NOT_READY, 0)
            return ER_DRIVE_NOT_READY

        if cmd[1] == 0:
            outpart = self.partitions.get(partition)
            if outpart is None:
                return partnf(), False
            outname = b""
            outpath = outpart.path()
        elif cmd[1] == 0x3d and cmd[2] == 0x50:
            partitionlist = True
        else:
            res = self.resolv_part(_cstr(cmd[1:]), False)
            if res is None:
                return partnf(), False
            outname, outpath, outpart = res
            outname = self.resolv_path(outname, outpath, outpart)
            if outname is None:
                if compat:
                    self.seterror(ER_PATH_NOT_FOUND, 0)
                return ER_PATH_NOT_FOUND, False

        if channel == 1:
            if compat:
                self.seterror(ER_NO_CHANNEL, 0)
            return ER_NO_CHANNEL, False

        if channel > 1 or not partitionlist:
            raw = channel > 1
            if partitionlist:
                # ideservd lists its working folder here (the -r root); use the default partition
                outpart = self.partitions.get(self.partitions.default) or self.partitions.get(0)
                if outpart is None:
                    return partnf(), False
                outpath = HostPath(outpart.root)
            try:
                directory = self.open_dir(outpart, outpath, 3 if raw else 2)
            except OSError as exc:
                status = self.errnotochannel15(_errno_of(exc))
                self.log(1, "PCLink: couldn't open the folder %s: %s" % (outpath, exc))
                return status, False
            if raw:
                self.buffer_rawdir(buffer, directory)
            else:
                self.buffer_cookeddir(buffer, directory, outpart.nr, outname,
                                      self.folder_title(outpart, outpath)
                                      if self.folder_titles else b"")
            directory.close()
            self.seterror(ER_OK, 0)
        else:
            self.buffer_partition(buffer, self.partitions.default)
            self.seterror(ER_OK, 0)
        self.log(1, "PCLink: list %s" % (outpath.shown(self.partitions) if outpath is not None
                                          else "the partitions"))
        return ER_OK, True

    @staticmethod
    def folder_title(part, path):
        """The name a PC folder's listing shows in its header: the share's name in
        the share's top folder, else the folder's own name as listings show it.
        ideservd leaves it blank.
        """
        if not path.names:
            return part.name
        filled = fillname(host_to_petscii(path.names[-1]), True, b"")
        return filled[0] if filled else b""

    def buffer_cookeddir(self, buffer, directory, partition, outname, title=b""):
        name, typ = b"*", b"*"
        if outname is not None:
            name, typ, _ = convertfilename(outname, 0x3d, b"*")
        if not name:
            name = b"*"
        total = 0
        image = getattr(directory, "image", None)
        if image is not None:
            # A disk image: its own name and ID, as the drive would show them.
            title = image.disk_name()[:16].replace(b"\0", b" ").ljust(16, b" ")
            ident = image.disk_id().replace(b"\0", b" ").replace(b"\xa0", b" ")
            buffer.append(b"\1\4\1\1" + bytes((partition & 0xff,)) + b"\0\x12\x22" + title
                          + b"\x22\x20" + ident + b"\0")
        else:
            buffer.append(b"\1\4\1\1" + bytes((partition & 0xff,)) + b"\0\x12\x22"
                          + title[:16].ljust(16, b" ") + b"\x22\x20" + SYSTEMNAME + b"\0")
        while True:
            ent = directory.read()
            if ent is None:
                break
            if not matchname(ent.name, name):
                continue
            if not matchname(ent.filetype, typ):
                continue
            if ent.hidden:
                continue
            line, ln = directory_entry_cook(ent)
            total = min(total + ln, 65535)
            buffer.append(line)
        if image is not None:
            free = min(image.blocks_free(), 65535)
            buffer.append(b"\1\1" + bytes((free & 0xff, free >> 8)) + b"BLOCKS FREE.             \0\0\0")
            return
        buffer.append(b"\1\1" + bytes((total & 0xff, total >> 8)) + b"BLOCKS USED.             \0\0\0")

    def buffer_rawdir(self, buffer, directory):
        buffer.append(b"I" + b" " * 16 + bytes(8) + bytes((A_DIR,)) + b"DIR" + bytes(4))
        while True:
            ent = directory.read()
            if ent is None:
                break
            buffer.append(directory_rawread(ent))

    def buffer_partition(self, buffer, partition):
        buffer.append(b"\1\4\1\1\xff\0\x12\x22" + ("IDESERVD %s  " % VERSION2).encode("ascii")
                      + b"\x22\x20" + SYSTEMNAME + b"\0")
        n = 0
        for i in range(1, 255):
            p = self.partitions.get(i) if i <= PARTITION_NUM else None
            if p is None:
                continue
            ent = DirectoryEntry()
            ent.filetype = b"NET"
            ent.attrib = (A_WRITEABLE | A_DELETEABLE) if i == partition else \
                (A_WRITEABLE | A_DELETEABLE | A_CLOSED)
            ent.size = (i & 0xff) << 8
            ent.name = _cstr(p.name)
            line, _ = directory_entry_cook(ent)
            buffer.append(line)
            n += 1
        buffer.append(b"\1\1" + bytes((n & 0xff, 0)) + b"PARTITIONS.              \0\0\0")

    def _find_file(self, channel, cmd, compat):
        """The file part of openfile(): resolves the name and scans the folder.

        Returns a dict with status (None to go on), mode, overwrite, path, found,
        size, part, name, type, lname.
        """
        r = {"status": None, "mode": 0x52, "path": None, "found": False, "size": 0}
        overwrite = False
        for ch in cmd:
            if ch != 0x3a:
                continue
            if cmd[:1] == b"@":
                overwrite = True
            break
        r["overwrite"] = overwrite
        res = self.resolv_part(cmd[1:] if overwrite else cmd, False)
        if res is None:
            self.vlog("open #%d: partition not found" % channel)
            r["status"] = "partnf"
            return r
        outname, outpath, outpart = res
        r["part"] = outpart
        outname = self.resolv_path(outname, outpath, outpart)
        if outname is None:
            r["status"] = "pathnf"
            return r
        typ = b"PRG" if channel == 1 else b"*"
        name, typ, mode = convertfilename(outname, 0x2c, typ)
        if mode is not None:
            r["mode"] = mode
        if channel == 0:
            r["mode"] = 0x52
        if channel == 1:
            r["mode"] = 0x57
        if not name:
            r["status"] = "missing"
            return r
        kind = A_LNK if self.extended and typ == b"LNK" else A_NORMAL  # ,J: the link itself
        for _ in range(LINK_DEPTH + 1):
            try:
                directory = self.open_dir(outpart, outpath, 0)
            except OSError as exc:
                r["status"] = "direrror"
                r["errno"] = _errno_of(exc)
                self.log(1, "PCLink: couldn't open the folder %s: %s" % (outpath, exc))
                return r
            filename, ent = self.find_entry(directory, lambda ent, match: (
                (ent.attrib & (A_ANY | A_CLOSED)) == (A_CLOSED | kind)
                and match(ent.name, name) and match(ent.filetype, typ)))
            if filename is not None:
                outpath.append(filename)
                r["found"] = True
                r["size"] = ent.size
            in_image = directory.image is not None
            directory.close()
            if r["found"] or not in_image or kind == A_LNK or typ != b"*" \
                    or r["mode"] != 0x52 or not self.extended:
                break
            # a link of that name is opened as what its path names
            target = self.link_target(outpart, outpath, name)
            if target is None:
                break
            if target is False:
                r["status"] = "pathnf"
                return r
            outpath, rest = target
            name, typ, _ = convertfilename(rest, 0x2c, b"*")
        else:
            r["status"] = "pathnf"  # links that lead on and on (a loop)
            return r
        if not r["found"] and in_image:  # a new file in a disk image: C64 name and type
            outpath.append(_new_member(name, typ))
            if r["mode"] == 0x57 and cfs_image.file_name_type(
                    name, b"PRG" if kind == A_LNK else typ) is None:
                r["status"] = "invalid"
        elif not r["found"]:
            lname = convertc64name(name, typ, self.nameconversion)
            outpath.appendc64(lname)
            if r["mode"] == 0x57 and invalid_c64name(lname):
                r["status"] = "invalid"
        r["path"] = outpath
        return r

    def _open_buffer(self, buffer, fd, path, append=False):
        self.buffers_close_name(path.host())
        if isinstance(fd, ImageFile):
            fd.append = append
        buffer.file = fd if isinstance(fd, ImageFile) else HostFile(fd, append)
        buffer.path = path.host()
        buffer.shown = path.shown(self.partitions)
        buffer.started = self.command_started
        buffer.nread = 0
        buffer.nwritten = 0

    def log_close(self, buffer, saved=None):
        """The close line: what moved, how long since the open, and how fast.

        saved: the length the C64 gave at the close of a save (the sector protocol).
        """
        shown = getattr(buffer, "shown", "?")
        seconds = time.perf_counter() - buffer.started
        if saved is not None:
            self.log(1, "PCLink: saved %s: %s" % (shown, transfer_text(saved, seconds)))
        elif buffer.nread and buffer.nwritten:
            self.log(1, "PCLink: closed %s: read {:,} and wrote %s".format(buffer.nread) % (
                shown, transfer_text(buffer.nwritten, seconds)))
        elif buffer.nwritten:
            self.log(1, "PCLink: saved %s: %s" % (shown, transfer_text(buffer.nwritten, seconds)))
        elif buffer.nread:
            self.log(1, "PCLink: loaded %s: %s" % (shown, transfer_text(buffer.nread, seconds)))
        else:
            self.log(1, "PCLink: closed %s" % shown)

    def log_open(self, mode, path, failed, status):
        verb = {0x52: "load", 0x57: "save", 0x41: "append to", 0x4d: "modify"}.get(mode, "open")
        what = path.shown(self.partitions) if path else "?"
        if failed:
            self.log(1, "PCLink: %s %s failed%s" % (
                verb, what, (", error %d" % status) if status is not None else ""))
        else:
            self.log(1, "PCLink: %s %s" % (verb, what))

    def openfile(self, d, flags):
        usecrc = flags & FLAG_USE_CRC
        r0, cmd, r = self._read_command(d, usecrc)
        channel = r0 & 0x0f
        buffer = self.buffers[channel]
        if self._check_end(d, usecrc, cmd, r, "Open"):
            return 1
        self.vlog("open #%d %r" % (channel, bytes(cmd)))
        buffer.close()
        buffer.filepos = 0
        status = ER_OK
        mode = 0x52
        length = 0
        if channel == 15:
            buffer.mode = CM_ERR
        elif cmd[:1] == b"$":
            status, ok = self._open_dir_listing(channel, cmd, False)
            if ok:
                if buffer.size & 511:  # padded with zeros to whole sectors
                    buffer.reserve(buffer.size + ((-buffer.size) & 511))
                length = buffer.size
        else:
            buffer.mode = CM_CLOSED
            f = self._find_file(channel, cmd, False)
            mode = f["mode"]
            st = f["status"]
            if st == "partnf":
                status = ER_DRIVE_NOT_READY
            elif st == "pathnf":
                status = ER_PATH_NOT_FOUND
            elif st == "missing":
                status = ER_MISSING_FILENAME
            elif st == "direrror":
                status = self.errnotochannel15(f["errno"])
            elif st == "invalid":
                status = ER_INVALID_FILENAME
            elif mode == 0x57:
                length = 0
                if f["found"] and not f["overwrite"]:
                    status = ER_FILE_EXISTS
                else:
                    try:
                        fd = self.fs_open(f["part"], f["path"], os.O_CREAT | os.O_RDWR | (
                            os.O_TRUNC if f["overwrite"] else os.O_EXCL) | getattr(os, "O_BINARY", 0))
                    except OSError as exc:
                        status = self.errnotochannel15(_errno_of(exc))
                    else:
                        self._open_buffer(buffer, fd, f["path"])
                        buffer.mode = CM_FILE
                        buffer.filesize = 0
                        buffer.modified = 0
                        status = ER_OK
            else:
                if not f["found"]:
                    status = ER_FILE_NOT_FOUND
                else:
                    oflags = (os.O_RDONLY if mode == 0x52 else os.O_RDWR) | getattr(os, "O_BINARY", 0)
                    try:
                        fd = self.fs_open(f["part"], f["path"], oflags)
                    except OSError as exc:
                        status = self.errnotochannel15(_errno_of(exc))
                    else:
                        if isinstance(fd, ImageFile):
                            length = fd.size
                        elif WINDOWS:
                            length = f["size"]
                        else:
                            try:
                                size = os.fstat(fd).st_size
                                length = size if size <= U32 else U32
                            except OSError:
                                length = 0
                        self._open_buffer(buffer, fd, f["path"])
                        buffer.mode = CM_FILE
                        buffer.filesize = length
                        buffer.modified = -1 if mode == 0x52 else 0
                        status = ER_OK
            self.log_open(mode, f["path"], status != ER_OK, status)
        if status == ER_UNKNOWN_ERROR:
            status = ER_READ_ERROR
        if d.mode == M_ETHERNET:
            # Over ethernet: the length first, then the mode and the status.
            buf = (length & U32).to_bytes(4, "little") + bytes((mode, status | 0x80))
        else:
            buf = bytes((status | 0x80, mode)) + (length & U32).to_bytes(4, "little")
            if usecrc:
                self.crc.clear()
                self.crc.add_block(buf)
        d.sendbytes(buf)
        return self.send_trailer(d, usecrc)

    def _get_frame(self, d, usecrc, n, frame, what):
        """Reads a fixed command frame of n bytes plus the frame byte (and CRC).

        Over ethernet just the n bytes: no frame byte or CRC there.
        """
        if d.mode == M_ETHERNET:
            buf = d.getbytes(n)
            if d.done() != DRIVER_SUCCESS:
                return None, 1
            return buf, 0
        buf = d.getbytes(n + (2 if usecrc else 1))
        if d.done() != DRIVER_SUCCESS:
            return None, 1
        if buf[-1] != frame:
            return None, self.frame_error(what)
        if usecrc:
            self.crc.add_block(buf[:-1])
            if self.crc.get():
                return None, self.crc_error(what)
        return buf, 0

    def closefile(self, d, flags):
        usecrc = flags & FLAG_USE_CRC
        buf, err = self._get_frame(d, usecrc, 5, 0x5a, "Close")
        if buf is None:
            return err
        channel = buf[0] & 0x0f
        length = int.from_bytes(buf[1:5], "little")
        buffer = self.buffers[channel]
        if channel != 15 and buffer.mode == CM_FILE and buffer.file is not None:
            self.log_close(buffer, length if buffer.modified == 1 else None)
        if channel == 15:
            buffer.mode = CM_ERR
        else:
            if buffer.file is not None:
                if buffer.mode == CM_FILE and buffer.modified == 1 and \
                        (length != buffer.filesize or buffer.filesize == U32):
                    try:
                        buffer.file.truncate(length)
                    except OSError as exc:
                        self.log(1, "PCLink: close: couldn't truncate: %s" % exc)
                buffer.close()
            buffer.mode = CM_CLOSED
            buffer.free()
        return self._status_reply(d, usecrc, ER_OK)

    def _status_reply(self, d, usecrc, status):
        """The status byte; over ethernet twice (and no CRC)."""
        d.sendb(0x80 | status)
        if d.mode == M_ETHERNET:
            d.sendb(0x80 | status)
        elif usecrc:
            self.crc.first(0x80 | status)
        return self.send_trailer(d, usecrc)

    def readfile(self, d, flags):
        usecrc = flags & FLAG_USE_CRC
        buf, err = self._get_frame(d, usecrc, 5, 0x5a, "Read")
        if buf is None:
            return err
        channel = buf[0] & 0x0f
        address = int.from_bytes(buf[1:4], "little")
        sectors = buf[4]
        buffer = self.buffers[channel]
        self.vlog("read #%d: %06x %d sector(s)" % (channel, address, sectors))
        eth = d.mode == M_ETHERNET
        if sectors > 128 or sectors == 0 or (eth and sectors > 2):
            self.log(1, "PCLink: read: invalid sector count")
            return self._status_reply(d, usecrc, ER_READ_ERROR)
        if buffer.mode not in (CM_DIR, CM_ERR) and (buffer.mode != CM_FILE or buffer.file is None):
            return self._status_reply(d, usecrc, ER_NO_CHANNEL)
        status = ER_OK
        if buffer.mode == CM_FILE:
            buffer.reserve(sectors * 512 if eth else 512)
            if buffer.filepos != address:
                try:
                    buffer.file.seek(address << 8)
                except OSError as exc:
                    buffer.filepos = U32
                    self.log(1, "PCLink: read: couldn't seek: %s" % exc)
                    return self._status_reply(d, usecrc, ER_READ_ERROR)
                buffer.filepos = address
        if eth:
            return self._readfile_eth(d, buffer, sectors)
        d.sendb(0x80 | status)
        if usecrc:
            self.crc.first(0x80 | status)
            d.sendb(self.crc.get())
        d.sendb(0x5a)
        while sectors:
            err = 0
            if buffer.mode == CM_FILE:
                try:
                    data = buffer.file.read(512)
                except OSError as exc:
                    data = b""
                    err = _errno_of(exc)
                buffer.nread += len(data)
                if len(data) != 512:
                    if data:
                        buffer.filepos = U32
                    data = data + bytes(512 - len(data))
                    if err:
                        status = self.errnotochannel15(err)
                        self.log(1, "PCLink: read: couldn't read: %s" % os.strerror(err))
                else:
                    buffer.filepos = (buffer.filepos + 2) & U32
            else:
                data = buffer.chunk(buffer.pointer, 512)
            d.sendbytes(data)
            if status == ER_UNKNOWN_ERROR:
                status = ER_READ_ERROR
            d.sendb(0x80 | status)
            if usecrc:
                self.crc.clear()
                self.crc.add_block(data)
                self.crc.add_byte(0x80 | status)
                d.sendb(self.crc.get())
            d.sendb(0x5a)
            if err:
                break
            buffer.pointer += 512
            sectors -= 1
        return 1 if d.flush() != DRIVER_SUCCESS else 0

    def _readfile_eth(self, d, buffer, sectors):
        """readfile() over ethernet: all the sectors (1 or 2), then the status twice."""
        status = ER_OK
        n = sectors * 512
        if buffer.mode == CM_FILE:
            err = 0
            try:
                data = buffer.file.read(n)
            except OSError as exc:
                data = b""
                err = _errno_of(exc)
            buffer.nread += len(data)
            if len(data) != n:
                if len(data) & 511:
                    buffer.filepos = U32
                else:
                    buffer.filepos = (buffer.filepos + (len(data) >> 8)) & U32
                data = data + bytes(n - len(data))
                if err:
                    status = self.errnotochannel15(err)
                    self.log(1, "PCLink: read: couldn't read: %s" % os.strerror(err))
            else:
                buffer.filepos = (buffer.filepos + sectors * 2) & U32
        else:
            data = buffer.chunk(buffer.pointer, n)
        d.sendbytes(data)
        if status == ER_UNKNOWN_ERROR:
            status = ER_READ_ERROR
        d.sendb(0x80 | status)
        d.sendb(0x80 | status)
        if d.flush() != DRIVER_SUCCESS:
            return 1
        buffer.pointer += n
        return 0

    def writefile(self, d, flags):
        usecrc = flags & FLAG_USE_CRC
        usepadding = flags & FLAG_USE_PADDING
        buf, err = self._get_frame(d, usecrc, 5, 0x5a, "Write")
        if buf is None:
            return err
        channel = buf[0] & 0x0f
        address = int.from_bytes(buf[1:4], "little")
        sectors = buf[4]
        buffer = self.buffers[channel]
        self.vlog("write #%d: %06x %d sector(s)" % (channel, address, sectors))
        eth = d.mode == M_ETHERNET
        if sectors > 128 or sectors == 0 or (eth and sectors > 2):
            self.log(1, "PCLink: write: invalid sector count")
            return self._status_reply(d, usecrc, ER_WRITE_ERROR)
        if buffer.mode != CM_FILE or buffer.file is None or buffer.modified == -1:
            return self._status_reply(d, usecrc, ER_NO_CHANNEL)
        buffer.reserve(512 * sectors if eth else 514)
        if buffer.filepos != address:
            try:
                buffer.file.seek(address << 8)
            except OSError as exc:
                buffer.filepos = U32
                self.log(1, "PCLink: write: couldn't seek: %s" % exc)
                return self._status_reply(d, usecrc, ER_WRITE_ERROR)
            buffer.filepos = address
        if eth:
            return self._writefile_eth(d, buffer, sectors)
        status = ER_OK
        err = 0
        if self._status_reply(d, usecrc, status):
            return 1
        frame_len = 514 if (usepadding or usecrc) else 513
        if sectors > 1:
            d.turn(-1)
        while sectors:
            if sectors == 1:
                d.turn(0x5a)
            data = d.getbytes(frame_len)
            if d.done() != DRIVER_SUCCESS:
                return 1
            if data[frame_len - 1] != 0x5a:
                return self.frame_error("Write")
            if usecrc:
                self.crc.clear()
                self.crc.add_block(data[:513])
                if self.crc.get():
                    return self.crc_error("Write")
            if err == 0:
                try:
                    buffer.file.write(data[:512])
                    buffer.nwritten += 512
                except OSError as exc:
                    err = _errno_of(exc)
                if buffer.modified == 0:
                    buffer.modified = 1
            buffer.filepos = (buffer.filepos + 2) & U32
            sectors -= 1
            if sectors == 0:
                if err != 0:
                    buffer.filepos = U32
                    buffer.filesize = U32
                    status = self.errnotochannel15(err)
                    self.log(1, "PCLink: write: couldn't write: %s" % os.strerror(err))
                else:
                    filesize = (buffer.filepos << 8) & U32
                    if filesize > buffer.filesize:
                        buffer.filesize = filesize
                if status == ER_UNKNOWN_ERROR:
                    status = ER_WRITE_ERROR
                if self._status_reply(d, usecrc, status):
                    return 1
                if err:
                    break
        return 0

    def _writefile_eth(self, d, buffer, sectors):
        """writefile() over ethernet: the sectors came in the same telegram; status twice."""
        n = 512 * sectors
        data = d.getbytes(n)
        if d.done() != DRIVER_SUCCESS:
            return 1
        status = ER_OK
        try:
            buffer.file.write(data)
            buffer.nwritten += n
        except OSError as exc:
            err = _errno_of(exc)
            buffer.filepos = U32
            buffer.filesize = U32
            status = self.errnotochannel15(err)
            self.log(1, "PCLink: write: couldn't write: %s" % os.strerror(err))
        else:
            buffer.filepos = (buffer.filepos + sectors * 2) & U32
            filesize = (buffer.filepos << 8) & U32
            if filesize > buffer.filesize:
                buffer.filesize = filesize
        if buffer.modified == 0:
            buffer.modified = 1
        if status == ER_UNKNOWN_ERROR:
            status = ER_WRITE_ERROR
        d.sendb(0x80 | status)
        d.sendb(0x80 | status)
        return 1 if d.flush() != DRIVER_SUCCESS else 0

    # --- compat.c --------------------------------------------------------------

    def openfile_compat(self, d, flags):
        usecrc = flags & FLAG_USE_CRC
        r0, cmd, r = self._read_command(d, usecrc)
        channel = r0 & 0x0f
        buffer = self.buffers[channel]
        eth = d.mode == M_ETHERNET
        if usecrc and not eth:
            buf = d.getbytes(2)
            if d.done() != DRIVER_SUCCESS:
                return 1
            if buf[1] != 0x00 or r != 0:
                return self.frame_error("Open")
            self.crc.add_block(cmd + b"\0")
            self.crc.add_byte(buf[0])
            if self.crc.get():
                return self.crc_error("Open")
        else:
            if d.done() != DRIVER_SUCCESS:
                return 1
            if not eth and r != 0:
                return self.frame_error("Open")
        self.vlog("open #%d %r (compat)" % (channel, bytes(cmd)))
        buffer.close()
        status = OPEN_ERR
        mode = 0x52
        if channel == 15:
            buffer.mode = CM_ERR
            self.commandchannel(cmd)
            status = OPEN_STATUS
        elif cmd[:1] == b"$":
            _, ok = self._open_dir_listing(channel, cmd, True)
            if ok:
                status = OPEN_RONLY
        elif cmd:
            buffer.mode = CM_CLOSED
            f = self._find_file(channel, cmd, True)
            mode = f["mode"]
            st = f["status"]
            if st == "partnf":
                self.seterror(ER_DRIVE_NOT_READY, 0)
            elif st == "pathnf":
                self.seterror(ER_PATH_NOT_FOUND, 0)
            elif st == "missing":
                self.seterror(ER_MISSING_FILENAME, 0)
            elif st == "direrror":
                self.errnotochannel15(f["errno"])
            elif st == "invalid":
                status = ER_INVALID_FILENAME
            elif mode == 0x57:
                if f["found"] and not f["overwrite"]:
                    self.seterror(ER_FILE_EXISTS, 0)
                else:
                    try:
                        fd = self.fs_open(f["part"], f["path"], os.O_CREAT | os.O_WRONLY | (
                            os.O_TRUNC if f["overwrite"] else os.O_EXCL) | getattr(os, "O_BINARY", 0))
                    except OSError as exc:
                        self.errnotochannel15(_errno_of(exc))
                    else:
                        self._open_buffer(buffer, fd, f["path"])
                        buffer.mode = CM_COMPAT
                        status = OPEN_WONLY
            elif not f["found"]:
                self.seterror(ER_FILE_NOT_FOUND, 0)
            elif mode == 0x52:
                try:
                    fd = self.fs_open(f["part"], f["path"], os.O_RDONLY | getattr(os, "O_BINARY", 0))
                except OSError as exc:
                    self.errnotochannel15(_errno_of(exc))
                else:
                    self._open_buffer(buffer, fd, f["path"])
                    buffer.mode = CM_COMPAT
                    status = OPEN_RONLY
            elif mode == 0x41:
                try:
                    fd = self.fs_open(f["part"], f["path"], os.O_WRONLY | getattr(os, "O_BINARY", 0))
                except OSError as exc:
                    self.errnotochannel15(_errno_of(exc))
                else:
                    self._open_buffer(buffer, fd, f["path"], append=True)
                    buffer.mode = CM_COMPAT
                    status = OPEN_WONLY
            else:
                self.seterror(ER_FILE_TYPE_MISMATCH, 0)
            self.log_open(mode, f["path"], buffer.mode != CM_COMPAT, None)
        d.sendb(status)
        if eth:
            d.sendb(status)
        return 1 if d.flush() != DRIVER_SUCCESS else 0

    def readfile_compat(self, d, flags):
        usecrc = flags & FLAG_USE_CRC
        eth = d.mode == M_ETHERNET
        if eth:
            # Over ethernet: the channel and a one-byte count, 0 meaning 256.
            buf = d.getbytes(2)
            if d.done() != DRIVER_SUCCESS:
                return 1
            nbytes = buf[1] if buf[1] else 256
        else:
            buf, err = self._get_frame(d, usecrc, 3, 0x00, "Read")
            if buf is None:
                return err
            nbytes = buf[1] + buf[2] * 0x100
            if nbytes == 0:
                nbytes = 65536
        channel = buf[0] & 0x0f
        buffer = self.buffers[channel]
        self.vlog("read #%d: %d bytes" % (channel, nbytes))
        if not eth:
            d.sendb(0)
        if buffer.mode not in (CM_DIR, CM_ERR) and (buffer.mode != CM_COMPAT or buffer.file is None):
            d.sendb(0)
            d.sendb(0)
            if eth:
                return 1 if d.flush() != DRIVER_SUCCESS else 0
            if usecrc:
                self.crc.first(0)
                self.crc.add_byte(0)
                d.sendb(self.crc.get())
            d.sendb(0)
            return 1 if d.flush() != DRIVER_SUCCESS else 0
        status = 0
        if buffer.mode == CM_COMPAT:
            try:
                data = buffer.file.read(nbytes)
                if len(data) < nbytes:
                    status = 0x42
                elif buffer.file.peek_eof():
                    status = 0x40
            except OSError:
                data = b""
                status = 0x42
            nbytes = len(data)
            buffer.nread += nbytes
        else:
            length = buffer.size
            if buffer.mode == CM_ERR:
                buffer.reserve(length + 1)
                buffer.data[length] = 0x0d
                length += 1
            j = buffer.pointer
            avail = length - j
            if nbytes == avail:
                status = 0x40
            elif nbytes > avail:
                nbytes = max(avail, 0)
                status = 0x42
            data = buffer.chunk(j, nbytes)
            buffer.pointer += nbytes
        if eth:
            # Over ethernet: "any data", the count, the data backwards, padded to
            # an even length with the status, then the status twice.
            d.sendb(1 if nbytes > 0 else 0)
            d.sendb(nbytes & 0xff)
            d.sendbytes(data[::-1])
            if nbytes & 1:
                d.sendb(status)
            d.sendb(status)
            d.sendb(status)
            if d.flush() != DRIVER_SUCCESS:
                return 1
            if buffer.mode == CM_ERR and buffer.size + 1 >= buffer.pointer:
                self.seterror(ER_OK, 0)
            return 0
        inv = ~nbytes & 0xffff
        d.sendb(inv & 0xff)
        d.sendb(inv >> 8)
        d.sendbytes(data)
        if usecrc:
            self.crc.first(inv & 0xff)
            self.crc.add_byte(inv >> 8)
            self.crc.add_block(data)
            d.sendb(self.crc.get())
        d.sendb(status)
        if d.flush() != DRIVER_SUCCESS:
            return 1
        if buffer.mode == CM_ERR and buffer.size + 1 >= buffer.pointer:
            self.seterror(ER_OK, 0)
        return 0

    def closefile_compat(self, d, flags):
        usecrc = flags & FLAG_USE_CRC
        buf, err = self._get_frame(d, usecrc, 1, 0x00, "Close")
        if buf is None:
            return err
        channel = buf[0] & 0x0f
        buffer = self.buffers[channel]
        if buffer.mode == CM_COMPAT and channel != 15 and buffer.file is not None:
            self.log_close(buffer)
        if buffer.mode == CM_COMPAT:
            buffer.close()
            if channel == 15:
                buffer.mode = CM_ERR
            else:
                buffer.mode = CM_CLOSED
                buffer.free()
        d.sendb(0)
        if d.mode == M_ETHERNET:
            d.sendb(0)
        return 1 if d.flush() != DRIVER_SUCCESS else 0

    def writefile_compat(self, d, flags):
        if d.mode == M_ETHERNET:
            return self._writefile_compat_eth(d, flags)
        usecrc = flags & FLAG_USE_CRC
        buf = d.getbytes(5 if usecrc else 4)
        channel = buf[0] & 0x0f
        buffer = self.buffers[channel]
        nbytes = buf[1]
        if d.done() != DRIVER_SUCCESS:
            return 1
        if buf[-1] != 0x00:
            return self.frame_error("Write")
        if usecrc:
            self.crc.add_block(buf[:-1])
            if self.crc.get():
                return self.crc_error("Write")
        nbytes |= buf[2] * 0x100
        self.vlog("write #%d: %d bytes" % (channel, nbytes))
        if buffer.mode == CM_ERR:
            d.sendb(0)
            if d.flush() != DRIVER_SUCCESS:
                return 1
            cmd = d.getbytes(nbytes + 2 if usecrc else nbytes + 1)
            if d.done() != DRIVER_SUCCESS:
                return 1
            if cmd[nbytes + 1 if usecrc else nbytes] != 0x00:
                return self.frame_error("Write")
            if usecrc:
                self.crc.clear()
                self.crc.add_block(cmd[:nbytes + 1])
                if self.crc.get():
                    return self.crc_error("Write")
            d.sendb(0)
            if d.flush() != DRIVER_SUCCESS:
                return 1
            end = nbytes - (1 if nbytes and cmd[nbytes - 1] == 0x0d else 0)
            self.commandchannel(cmd[:end])
            return 0
        if buffer.mode != CM_COMPAT:
            d.done()
            self.log(1, "PCLink: write: not writeable")
            d.sendb(2)
            return 1 if d.flush() != DRIVER_SUCCESS else 0
        d.sendb(0)
        if d.flush() != DRIVER_SUCCESS:
            return 1
        total = nbytes + 2 if usecrc else nbytes + 1
        if total >= 1024:
            offs = total - 512
            d.turn(-1)
            data = d.getbytes(offs)
            if d.done() != DRIVER_SUCCESS:
                return 1
            d.turn(0)
            data += d.getbytes(512)
        else:
            data = d.getbytes(total)
        if d.done() != DRIVER_SUCCESS:
            return 1
        if data[total - 1] != 0x00:
            return self.frame_error("Write")
        if usecrc:
            self.crc.clear()
            self.crc.add_block(data[:nbytes + 1])
            if self.crc.get():
                return self.crc_error("Write")
        try:
            buffer.file.write(data[:nbytes])
            buffer.nwritten += nbytes
            d.sendb(0)
        except OSError as exc:
            self.errnotochannel15(_errno_of(exc))
            self.log(1, "PCLink: write: couldn't write: %s" % exc)
            d.sendb(2)
        return 1 if d.flush() != DRIVER_SUCCESS else 0

    def _writefile_compat_eth(self, d, flags):
        """writefile_compat() over ethernet.

        The request is the channel, a one-byte count, a byte the server ignores,
        then the data, all in one telegram; the answer is 0 or 2, twice.
        """
        buf = d.getbytes(3)
        channel = buf[0] & 0x0f
        buffer = self.buffers[channel]
        nbytes = buf[1]
        self.vlog("write #%d: %d bytes" % (channel, nbytes))
        if buffer.mode == CM_ERR:
            cmd = d.getbytes(nbytes)
            if d.done() != DRIVER_SUCCESS:
                return 1
            d.sendb(0)
            d.sendb(0)
            if d.flush() != DRIVER_SUCCESS:
                return 1
            end = nbytes - (1 if nbytes and cmd[nbytes - 1] == 0x0d else 0)
            self.commandchannel(cmd[:end])
            return 0
        if buffer.mode != CM_COMPAT:
            d.done()
            self.log(1, "PCLink: write: not writeable")
            d.sendb(2)
            d.sendb(2)
            return 1 if d.flush() != DRIVER_SUCCESS else 0
        data = d.getbytes(nbytes)
        if d.done() != DRIVER_SUCCESS:
            return 1
        try:
            buffer.file.write(data)
            buffer.nwritten += nbytes
            d.sendb(0)
            d.sendb(0)
        except OSError as exc:
            self.errnotochannel15(_errno_of(exc))
            self.log(1, "PCLink: write: couldn't write: %s" % exc)
            d.sendb(2)
            d.sendb(2)
        return 1 if d.flush() != DRIVER_SUCCESS else 0

    # --- ideservd.c serve() ------------------------------------------------------

    HANDLERS = {
        0x4e: ("openfile", 0), 0xce: ("openfile", 0),
        0x47: ("readfile", 0), 0xc7: ("readfile", 0),
        0x50: ("writefile", FLAG_USE_PADDING), 0x53: ("writefile", 0), 0xd3: ("writefile", 0),
        0x44: ("closefile", 0), 0xc4: ("closefile", 0),
        0x49: ("statuserror", 0), 0xc9: ("statuserror", 0),
        0x4f: ("openfile_compat", 0), 0xcf: ("openfile_compat", 0),
        0x52: ("readfile_compat", 0), 0xd2: ("readfile_compat", 0),
        0x57: ("writefile_compat", 0), 0xd7: ("writefile_compat", 0),
        0x43: ("closefile_compat", 0), 0xc3: ("closefile_compat", 0),
    }

    def serve(self, d, stop=None):
        """Answers commands until the link drops (or stop is set)."""
        while stop is None or not stop.is_set():
            b = d.wait(0x5a)
            if b < 0:
                return
            flags = FLAG_VERBOSE if self.verbose else 0
            if b >= 0x80:
                self.crc.first(b)
                flags |= FLAG_USE_CRC
            if b == 0x00:
                continue
            self.command_started = time.perf_counter()
            handler = self.HANDLERS.get(b)
            if handler is None:
                self.log(1, "PCLink: unknown command %02X" % b)
                ret = b
            else:
                try:
                    ret = getattr(self, handler[0])(d, flags | handler[1])
                except Exception as exc:  # anything the translation didn't foresee
                    self.log(1, "PCLink: %s failed: %r" % (handler[0], exc))
                    ret = 1
            if ret != 0:
                if d.clean():
                    self.log(1, "PCLink: timeout")


def run_link(server, driver, stop):
    """ideservd.c PCLinkLoop(): connect, serve, and connect again after a drop.

    The partitions (and each one's current folder) survive a reconnect, as in
    ideservd; the channels and the error channel start over.
    """
    while not stop.is_set():
        # driver_initialize(): at most one attempt a second
        while not stop.is_set():
            start = time.monotonic()
            if driver.initialize() == 0:
                break
            stop.wait(max(0.0, 1.0 - (time.monotonic() - start)))
        if stop.is_set():
            break
        try:
            server.serve(driver, stop)
        finally:
            driver.shutdown()
            server.log(1, "PCLink: %s disconnected" % driver.where())
        server.close_all()
        server.buffers_init()
    server.close_all()


def usb_target(spec):
    """For "usb" or "usb:DEVICE": (True, DEVICE or None); else (False, None).

    DEVICE is the serial number of the FTDI chip, or a tty path on Linux/macOS.
    """
    text = spec.strip()
    if text.lower() == "usb":
        return True, None
    if text[:4].lower() == "usb:":
        return True, text[4:].strip() or None
    return False, None


def target_name(spec):
    """A target as the log shows it."""
    is_usb, device = usb_target(spec)
    if is_usb:
        return "USB" + (" " + device if device else "")
    import pclink_eth
    is_eth, network, address = pclink_eth.parse_eth_target(spec)
    if is_eth:
        return "ethernet network %d" % network + (" on %s" % address if address else "")
    return "%s:%d" % parse_target(spec)


def make_driver(spec, log=None, stop=None):
    """The driver for one target: "usb[:DEVICE]", "eth[:N][@ADDRESS]" or HOST[:PORT]."""
    is_usb, device = usb_target(spec)
    if is_usb:
        import pclink_usb
        return pclink_usb.UsbDriver(device, log=log, stop=stop)
    import pclink_eth
    is_eth, network, address = pclink_eth.parse_eth_target(spec)
    if is_eth:
        return pclink_eth.EthDriver(network, address, log=log, stop=stop)
    host, port = parse_target(spec)
    return ViceDriver(host, port, log=log, stop=stop)


def parse_target(spec):
    """HOST[:PORT] (or [IPv6]:PORT) -> (host, port)."""
    if spec.startswith("["):
        host, _, rest = spec[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    elif spec.count(":") == 1:
        host, _, port = spec.partition(":")
    else:
        host, port = spec, ""
    if not host:
        raise ValueError("no host in %r" % spec)
    port = int(port) if port else DEFAULT_PORT
    if not 0 < port < 65536:
        raise ValueError("bad port in %r" % spec)
    return host, port


def start_link(shares, target, writable, follow_links=False, log=None, verbose=False, stop=None,
               images=False, nameconversion=NC_FORCEDOT, image_writes=False):
    """Starts a thread that serves the shares to one --pclink target; returns (thread, stop).

    target is HOST[:PORT] for the TCP link, or "usb" / "usb:DEVICE" for the IDE64 USB device.
    """
    stop = stop or threading.Event()
    log = log or (lambda level, text: None)
    driver = make_driver(target, log=log, stop=stop)
    server = PCLinkServer(partitions_from_shares(shares, writable), follow_links=follow_links,
                          nameconversion=nameconversion, log=log, verbose=verbose,
                          images=images, image_writes=image_writes)
    thread = threading.Thread(target=run_link, args=(server, driver, stop), daemon=True,
                              name="pclink-%s" % driver.where())
    thread.start()
    return thread, stop
