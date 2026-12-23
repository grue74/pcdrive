# SPDX-License-Identifier: GPL-2.0-or-later
"""PCLink over USB: the IDE64 USB device (an FTDI FT245R FIFO) for pclink.py.

A Python translation of usb.c from ideservd 0.35i:

    usb.c - A mostly working PCLink server for IDEDOS 0.9x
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

The bytes on the cable are the same FIFO stream the TCP link (vice.c) carries,
so only the transport differs. Three ways to reach the chip, tried in order:

- FTDI's D2XX library (ftd2xx.dll on Windows, installed with the FTDI driver;
  libftd2xx on Linux and macOS if FTDI's package is installed), as ideservd
  does on Windows;
- libftdi1 (Linux: `apt install libftdi1-2`; macOS: `brew install libftdi`),
  as ideservd does elsewhere;
- on Linux, the kernel's own FTDI serial driver: the device shows up as
  /dev/ttyUSBn and needs no library at all. Slower to answer than the other
  two (no event character), but it works out of the box.

All three are used through ctypes or the os module: no Python packages needed.
On Linux, a normal user needs access to the device; see README.md for
the udev rule.

The device is found as ideservd finds it: USB ID 0403:6001 with the
description "IDE64 USB DEVICE", else the first "FT245R USB FIFO". A serial
number (or, for the tty way, a device path) picks one when there are several.
"""

import ctypes
import ctypes.util
import errno
import glob
import os
import select
import sys
import threading
import time

from pclink import (DRIVER_EINTR, DRIVER_EIO, DRIVER_ENODEV, DRIVER_SUCCESS, EOF, Driver)

WINDOWS = sys.platform == "win32"
MACOS = sys.platform == "darwin"

M_USB = "usb"
FTDI_VID = 0x0403
FT245R_PID = 0x6001
IDE64_DESCRIPTION = b"IDE64 USB DEVICE"
FT245R_DESCRIPTION = b"FT245R USB FIFO"

READ_POLL = 0.1      # each wait for input gives up after this, so stop is seen
BYTE_TIMEOUT = 1.0   # timeout_set(1): one second for the next byte of a command
OBUF_SIZE = 4096     # ebufo


IN_USE = "in use by another program"


class UsbGone(Exception):
    """The device went away (unplugged): DRIVER_ENODEV."""


class UsbIOError(Exception):
    """Any other transfer error: DRIVER_EIO."""


def pick(devices, device):
    """usb.c's choice: the serial asked for, else IDE64 USB DEVICE, else FT245R USB FIFO.

    devices: [(serial bytes, description bytes, anything)]. Returns one entry or None.
    """
    if device:
        want = device.encode("utf-8", "replace") if isinstance(device, str) else device
        for d in devices:
            if d[0] == want:
                return d
        return None
    for d in devices:
        if d[1] == IDE64_DESCRIPTION:
            return d
    for d in devices:
        if d[1] == FT245R_DESCRIPTION:
            return d
    return None


def _text(b):
    return b.decode("utf-8", "replace") if isinstance(b, bytes) else str(b)


# --------------------------------------------------------------------------
# FTDI D2XX (the FTD2XX_API part of usb.c)
# --------------------------------------------------------------------------

FT_OK = 0
FT_DEVICE_NOT_FOUND = 2
FT_OPEN_BY_SERIAL_NUMBER = 1
FT_OPEN_BY_LOCATION = 4
FT_PURGE_RX = 1
FT_PURGE_TX = 2
FT_FLAGS_OPENED = 1


class FT_DEVICE_LIST_INFO_NODE(ctypes.Structure):
    _fields_ = [("Flags", ctypes.c_uint32), ("Type", ctypes.c_uint32), ("ID", ctypes.c_uint32),
                ("LocId", ctypes.c_uint32), ("SerialNumber", ctypes.c_char * 16),
                ("Description", ctypes.c_char * 64), ("ftHandle", ctypes.c_void_p)]


class D2xx:
    """ftd2xxl.c: FTDI's D2XX library, loaded at run time."""

    name = "FTDI D2XX"
    _lib = None
    _tried = False
    _lock = threading.Lock()

    @classmethod
    def library(cls):
        with cls._lock:
            if not cls._tried:
                cls._tried = True
                cls._lib = cls._load()
            return cls._lib

    @staticmethod
    def _load():
        if WINDOWS:
            names, loader = ["ftd2xx.dll", "ftd2xx64.dll"], ctypes.WinDLL
        elif MACOS:
            names, loader = ["libftd2xx.dylib", "/usr/local/lib/libftd2xx.dylib"], ctypes.CDLL
        else:
            names, loader = ["libftd2xx.so", "/usr/local/lib/libftd2xx.so"], ctypes.CDLL
        for name in names:
            try:
                lib = loader(name)
            except OSError:
                continue
            u32, p, h = ctypes.c_uint32, ctypes.POINTER, ctypes.c_void_p
            sigs = {
                "FT_CreateDeviceInfoList": [p(u32)],
                "FT_GetDeviceInfoList": [p(FT_DEVICE_LIST_INFO_NODE), p(u32)],
                "FT_OpenEx": [ctypes.c_void_p, u32, p(h)],
                "FT_Close": [h],
                "FT_ResetDevice": [h],
                "FT_Purge": [h, u32],
                "FT_SetTimeouts": [h, u32, u32],
                "FT_SetLatencyTimer": [h, ctypes.c_ubyte],
                "FT_SetChars": [h, ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_ubyte],
                "FT_GetQueueStatus": [h, p(u32)],
                "FT_Read": [h, ctypes.c_void_p, u32, p(u32)],
                "FT_Write": [h, ctypes.c_void_p, u32, p(u32)],
            }
            try:
                for fn, args in sigs.items():
                    f = getattr(lib, fn)
                    f.argtypes = args
                    f.restype = u32
            except AttributeError:
                continue
            return lib
        return None

    @classmethod
    def devices(cls):
        """[(serial, description, node)] of every FTDI device D2XX sees."""
        lib = cls.library()
        n = ctypes.c_uint32(0)
        if lib.FT_CreateDeviceInfoList(ctypes.byref(n)) != FT_OK:
            raise UsbIOError("FT_CreateDeviceInfoList failed")
        if n.value == 0:
            return []
        nodes = (FT_DEVICE_LIST_INFO_NODE * n.value)()
        if lib.FT_GetDeviceInfoList(nodes, ctypes.byref(n)) != FT_OK:
            return []
        return [(bytes(nd.SerialNumber), bytes(nd.Description), nd) for nd in nodes[:n.value]]

    @classmethod
    def open(cls, device):
        """The chosen device opened and set up as usb.c does, or None if there is none."""
        lib = cls.library()
        devices = cls.devices()
        chosen = pick(devices, device)
        if chosen is None:
            return None, devices
        serial, desc, node = chosen
        handle = ctypes.c_void_p()
        st = lib.FT_OpenEx(ctypes.c_void_p(node.LocId), FT_OPEN_BY_LOCATION, ctypes.byref(handle))
        if st != FT_OK:
            st = lib.FT_OpenEx(ctypes.c_char_p(serial), FT_OPEN_BY_SERIAL_NUMBER,
                               ctypes.byref(handle))
        if st != FT_OK:
            busy = " (another program has it open)" if node.Flags & FT_FLAGS_OPENED else ""
            raise UsbIOError("FT_OpenEx failed for %s%s" % (_text(serial), busy))
        dev = cls(lib, handle, serial, desc)
        lib.FT_ResetDevice(handle)
        lib.FT_Purge(handle, FT_PURGE_RX | FT_PURGE_TX)
        lib.FT_SetTimeouts(handle, int(READ_POLL * 1000), 10000)  # C64->PC, PC->C64
        lib.FT_SetLatencyTimer(handle, 1)
        return dev, devices

    def __init__(self, lib, handle, serial, desc):
        self.lib = lib
        self.handle = handle
        self.serial = serial
        self.description = desc

    def read(self, n):
        """What has arrived, up to n bytes; b"" after READ_POLL seconds of nothing."""
        q = ctypes.c_uint32(0)
        st = self.lib.FT_GetQueueStatus(self.handle, ctypes.byref(q))
        if st != FT_OK:
            raise UsbGone("FT_GetQueueStatus: %d" % st)
        want = min(n, q.value) if q.value else 1
        buf = ctypes.create_string_buffer(want)
        got = ctypes.c_uint32(0)
        st = self.lib.FT_Read(self.handle, buf, want, ctypes.byref(got))
        if st != FT_OK:  # usb.c: every read failure counts as the device gone
            raise UsbGone("FT_Read: %d" % st)
        return buf.raw[:got.value]

    def write(self, data):
        view = memoryview(bytes(data))
        while view:
            done = ctypes.c_uint32(0)
            chunk = bytes(view[:65536])
            st = self.lib.FT_Write(self.handle, chunk, len(chunk), ctypes.byref(done))
            if st == FT_DEVICE_NOT_FOUND:
                raise UsbGone("FT_Write: device not found")
            if st != FT_OK:
                raise UsbIOError("FT_Write: %d" % st)
            view = view[done.value:]

    def purge(self):
        self.lib.FT_Purge(self.handle, FT_PURGE_RX | FT_PURGE_TX)

    def set_event_char(self, ec, enable):
        self.lib.FT_SetChars(self.handle, ec & 0xff, 1 if enable else 0, 0, 0)

    def close(self):
        if self.handle:
            self.lib.FT_Close(self.handle)
            self.handle = None


# --------------------------------------------------------------------------
# libftdi1 (the other half of usb.c)
# --------------------------------------------------------------------------

class _FtdiDeviceList(ctypes.Structure):
    pass


_FtdiDeviceList._fields_ = [("next", ctypes.POINTER(_FtdiDeviceList)), ("dev", ctypes.c_void_p)]


class LibFtdi:
    """libftdi1 through ctypes."""

    name = "libftdi"
    _lib = None
    _tried = False
    _lock = threading.Lock()

    @classmethod
    def library(cls):
        with cls._lock:
            if not cls._tried:
                cls._tried = True
                cls._lib = cls._load()
            return cls._lib

    @staticmethod
    def _load():
        if WINDOWS:
            return None  # D2XX is the Windows way, as in ideservd
        names = [ctypes.util.find_library("ftdi1"), "libftdi1.so.2", "libftdi1.dylib",
                 "/opt/homebrew/lib/libftdi1.dylib", "/usr/local/lib/libftdi1.dylib"]
        for name in names:
            if not name:
                continue
            try:
                lib = ctypes.CDLL(name)
            except OSError:
                continue
            c, i, p = ctypes.c_void_p, ctypes.c_int, ctypes.POINTER
            lp = p(_FtdiDeviceList)
            sigs = {
                "ftdi_new": ([], c),
                "ftdi_free": ([c], None),
                "ftdi_usb_find_all": ([c, p(lp), i, i], i),
                "ftdi_list_free": ([p(lp)], None),
                "ftdi_usb_get_strings": ([c, c, ctypes.c_char_p, i, ctypes.c_char_p, i,
                                          ctypes.c_char_p, i], i),
                "ftdi_usb_open_dev": ([c, c], i),
                "ftdi_usb_close": ([c], i),
                "ftdi_usb_reset": ([c], i),
                "ftdi_set_error_char": ([c, ctypes.c_ubyte, ctypes.c_ubyte], i),
                "ftdi_set_event_char": ([c, ctypes.c_ubyte, ctypes.c_ubyte], i),
                "ftdi_read_data_set_chunksize": ([c, ctypes.c_uint], i),
                "ftdi_set_latency_timer": ([c, ctypes.c_ubyte], i),
                "ftdi_read_data": ([c, c, i], i),
                "ftdi_write_data": ([c, c, i], i),
                "ftdi_get_error_string": ([c], ctypes.c_char_p),
            }
            try:
                for fn, (args, res) in sigs.items():
                    f = getattr(lib, fn)
                    f.argtypes = args
                    f.restype = res
            except AttributeError:
                continue
            # ftdi_tcioflush in libftdi 1.5+, ftdi_usb_purge_buffers before
            purge = getattr(lib, "ftdi_tcioflush", None) or getattr(lib, "ftdi_usb_purge_buffers", None)
            if purge is None:
                continue
            purge.argtypes = [c]
            purge.restype = i
            lib.pcdrive_purge = purge
            return lib
        return None

    @classmethod
    def _error(cls, ctx, what):
        msg = cls.library().ftdi_get_error_string(ctx)
        return "%s: %s" % (what, _text(msg or b"error"))

    @classmethod
    def open(cls, device):
        lib = cls.library()
        ctx = lib.ftdi_new()
        if not ctx:
            raise UsbIOError("out of memory")
        lst = ctypes.POINTER(_FtdiDeviceList)()
        n = lib.ftdi_usb_find_all(ctx, ctypes.byref(lst), FTDI_VID, FT245R_PID)
        if n < 0:
            err = cls._error(ctx, "ftdi_usb_find_all")
            lib.ftdi_free(ctx)
            raise UsbIOError(err)
        devices = []
        node = lst
        while node:
            desc = ctypes.create_string_buffer(256)
            serial = ctypes.create_string_buffer(256)
            if lib.ftdi_usb_get_strings(ctx, node.contents.dev, None, 0, desc, 256, serial, 256) >= 0:
                devices.append((serial.value, desc.value, node.contents.dev))
            node = node.contents.next
        chosen = pick(devices, device)
        if chosen is None:
            lib.ftdi_list_free(ctypes.byref(lst))
            lib.ftdi_free(ctx)
            return None, devices
        if lib.ftdi_usb_open_dev(ctx, chosen[2]) != 0:
            err = cls._error(ctx, "ftdi_usb_open_dev")
            lib.ftdi_list_free(ctypes.byref(lst))
            lib.ftdi_free(ctx)
            raise UsbIOError(err)
        lib.ftdi_list_free(ctypes.byref(lst))
        if lib.ftdi_usb_reset(ctx) != 0:
            err = cls._error(ctx, "ftdi_usb_reset")
            lib.ftdi_usb_close(ctx)
            lib.ftdi_free(ctx)
            raise UsbIOError(err)
        lib.pcdrive_purge(ctx)
        lib.ftdi_set_error_char(ctx, 0, 0)
        lib.ftdi_read_data_set_chunksize(ctx, 512)
        lib.ftdi_set_latency_timer(ctx, 4)
        return cls(lib, ctx, chosen[0], chosen[1]), devices

    def __init__(self, lib, ctx, serial, desc):
        self.lib = lib
        self.ctx = ctx
        self.serial = serial
        self.description = desc

    def read(self, n):
        buf = ctypes.create_string_buffer(n)
        deadline = time.monotonic() + READ_POLL
        while True:
            got = self.lib.ftdi_read_data(self.ctx, buf, n)
            if got == -errno.ENODEV:
                raise UsbGone("ftdi_read_data: device gone")
            if got < 0:
                raise UsbIOError(self._error(self.ctx, "ftdi_read_data"))
            if got:
                return buf.raw[:got]
            # The chip answers every latency period even with nothing to say
            if time.monotonic() >= deadline:
                return b""
            time.sleep(0.001)

    def write(self, data):
        data = bytes(data)
        while data:
            n = self.lib.ftdi_write_data(self.ctx, data, len(data))
            if n == -errno.ENODEV:
                raise UsbGone("ftdi_write_data: device gone")
            if n < 0:
                raise UsbIOError(self._error(self.ctx, "ftdi_write_data"))
            data = data[n:]

    def purge(self):
        self.lib.pcdrive_purge(self.ctx)

    def set_event_char(self, ec, enable):
        self.lib.ftdi_set_event_char(self.ctx, ec & 0xff, 1 if enable else 0)

    def close(self):
        if self.ctx:
            self.lib.ftdi_usb_close(self.ctx)
            self.lib.ftdi_free(self.ctx)
            self.ctx = None


# --------------------------------------------------------------------------
# A tty: Linux's ftdi_sio (/dev/ttyUSBn), or a device path given by hand
# --------------------------------------------------------------------------

def _sysfs_usb(tty):
    """(serial, product) of the USB device behind /dev/ttyUSBn, from sysfs."""
    try:
        path = os.path.realpath("/sys/class/tty/%s/device" % tty)
    except OSError:
        return None
    for _ in range(4):
        path = os.path.dirname(path)
        try:
            with open(os.path.join(path, "idVendor")) as f:
                vid = int(f.read(), 16)
            with open(os.path.join(path, "idProduct")) as f:
                pid = int(f.read(), 16)
        except (OSError, ValueError):
            continue
        if (vid, pid) != (FTDI_VID, FT245R_PID):
            return None
        info = []
        for name in ("serial", "product"):
            try:
                with open(os.path.join(path, name), "rb") as f:
                    info.append(f.read().strip())
            except OSError:
                info.append(b"")
        return tuple(info)
    return None


class Tty:
    """A serial device node carrying the FIFO bytes; Linux and macOS only."""

    name = "tty"

    @staticmethod
    def library():
        return not WINDOWS or None

    @classmethod
    def devices(cls):
        found = []
        if sys.platform.startswith("linux"):
            for node in sorted(glob.glob("/dev/ttyUSB*")):
                info = _sysfs_usb(os.path.basename(node))
                if info:
                    found.append((info[0], info[1], node))
        return found

    @classmethod
    def open(cls, device):
        if device and str(device).startswith("/"):
            path, serial, desc = str(device), str(device).encode(), b"serial device"
            if not os.path.exists(path):
                return None, []
            devices = [(serial, desc, path)]
        else:
            devices = cls.devices()
            chosen = pick(devices, device)
            if chosen is None:
                return None, devices
            serial, desc, path = chosen
        import termios
        import tty as ttymod
        try:
            fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError as exc:
            raise UsbIOError("%s: %s" % (path, exc.strerror or exc))
        try:
            ttymod.setraw(fd)
            attrs = termios.tcgetattr(fd)
            attrs[2] |= termios.CLOCAL | termios.CREAD
            attrs[2] &= ~getattr(termios, "CRTSCTS", 0)
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            termios.tcflush(fd, termios.TCIOFLUSH)
            try:
                import fcntl
                fcntl.ioctl(fd, getattr(termios, "TIOCEXCL", 0x540C))
            except (ImportError, OSError):
                pass
        except termios.error as exc:
            os.close(fd)
            raise UsbIOError("%s: %s" % (path, exc))
        dev = cls(fd, path, serial, desc)
        dev.set_latency(1)
        return dev, devices

    def __init__(self, fd, path, serial, desc):
        self.fd = fd
        self.path = path
        self.serial = serial
        self.description = desc

    def set_latency(self, ms):
        """ftdi_sio waits 16 ms before sending a partial packet; 1 ms if we may change it."""
        node = "/sys/class/tty/%s/device/latency_timer" % os.path.basename(self.path)
        try:
            with open(node, "w") as f:
                f.write(str(ms))
        except OSError:
            pass

    @staticmethod
    def _gone(exc):
        return exc.errno in (errno.EIO, errno.ENXIO, errno.ENODEV, errno.EBADF)

    def read(self, n):
        try:
            r, _, _ = select.select([self.fd], [], [], READ_POLL)
            if not r:
                return b""
            data = os.read(self.fd, n)
        except BlockingIOError:
            return b""
        except OSError as exc:
            raise (UsbGone if self._gone(exc) else UsbIOError)(str(exc))
        if not data:
            raise UsbGone("%s closed" % self.path)
        return data

    def write(self, data):
        view = memoryview(bytes(data))
        while view:
            try:
                select.select([], [self.fd], [], 1.0)
                n = os.write(self.fd, view)
            except BlockingIOError:
                continue
            except OSError as exc:
                raise (UsbGone if self._gone(exc) else UsbIOError)(str(exc))
            view = view[n:]

    def purge(self):
        import termios
        try:
            termios.tcflush(self.fd, termios.TCIOFLUSH)
        except termios.error:
            pass

    def set_event_char(self, ec, enable):
        pass  # ftdi_sio offers no event character

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


BACKENDS = (D2xx, LibFtdi, Tty)


def open_device(device=None, backends=BACKENDS):
    """Opens the IDE64 USB device with the first back end that finds it.

    Returns (dev, None) or (None, why-not text). Raises UsbIOError when the
    device was found but couldn't be opened.
    """
    usable = [b for b in backends if b.library()]
    if not usable:
        return None, ("no way to reach USB devices: install the FTDI driver (Windows) or "
                      "libftdi1 (Linux: apt install libftdi1-2; macOS: brew install libftdi)")
    seen = []
    busy = 0
    for backend in usable:
        dev, devices = backend.open(device)
        if dev is not None:
            dev.backend = backend.name
            return dev, None
        for s, d, node in devices:
            if getattr(node, "Flags", 0) & FT_FLAGS_OPENED:
                busy += 1  # D2XX lists a device another program has open with no name
            else:
                seen.append("%s (%s)" % (_text(s), _text(d)))
    if busy:
        why = ("no free USB device: %s %s; if that is the IDE64 cable, close ideservd or "
               "the other PC Drive" % (
                   "an FTDI USB device is" if busy == 1 else "%d FTDI USB devices are" % busy,
                   IN_USE))
    else:
        why = "no usable USB device found for now"
    if seen:
        why += "; ignored: " + ", ".join(sorted(set(seen)))
    return None, why


# --------------------------------------------------------------------------
# The driver
# --------------------------------------------------------------------------

class UsbDriver(Driver):
    """usb.c: PCLink over the IDE64 USB device.

    Mid-command reads give up after a second without a byte; waiting for the
    next command has no time limit but notices stop within READ_POLL. Unlike
    the TCP link, bytes that arrive early are kept for the next command, as
    the FTDI chip keeps them.
    """

    mode = M_USB
    name = "USB"

    def __init__(self, device=None, log=None, stop=None, backends=BACKENDS):
        self.device = device
        self.log = log or (lambda level, text: None)
        self.stop = stop or threading.Event()
        self.backends = backends
        self.dev = None
        self.inited = False
        self.errno = DRIVER_EIO
        self.ibuf = b""
        self.ip = 0
        self.obuf = bytearray()
        self.timeout_expired = False
        self.last_ec = -1
        self.last_why = None

    def where(self):
        return "USB" + (" " + str(self.device) if self.device else "")

    def short_why(self):
        """A few words on why the device isn't open yet, for a status line, or None."""
        return IN_USE if self.last_why and IN_USE in self.last_why else None

    def initialize(self):
        self.errno = DRIVER_EIO
        self.inited = False
        try:
            dev, why = open_device(self.device, self.backends)
        except (UsbIOError, UsbGone) as exc:
            dev, why = None, str(exc)
        if dev is None:
            if why != self.last_why:  # once, not every second
                self.log(1, "PCLink: %s: %s" % (self.where(), why))
                self.last_why = why
            return 1
        self.last_why = None
        self.dev = dev
        self.ibuf = b""
        self.ip = 0
        self.obuf = bytearray()
        self.timeout_expired = False
        self.last_ec = -1
        self.log(1, "PCLink: connected to USB device %s (%s) through %s" % (
            _text(dev.serial), _text(dev.description), dev.backend))
        self.inited = True
        return 0

    # --- input --------------------------------------------------------------

    def _fail(self, exc):
        self.errno = DRIVER_ENODEV if isinstance(exc, UsbGone) else DRIVER_EIO
        if self.inited:
            self.log(1, "PCLink: USB: %s" % exc)

    def _fill(self, deadline):
        """Gets more input; False on timeout, error or stop."""
        while True:
            if self.stop.is_set():
                self.errno = DRIVER_EINTR
                return False
            try:
                data = self.dev.read(OBUF_SIZE)
            except (UsbGone, UsbIOError) as exc:
                self._fail(exc)
                return False
            if data:
                self.ibuf, self.ip = data, 0
                return True
            if deadline is not None and time.monotonic() >= deadline:
                self.timeout_expired = True
                self.errno = DRIVER_EIO
                return False

    def getb(self, use_timeout):
        if self.errno != DRIVER_SUCCESS:
            return EOF
        if self.ip >= len(self.ibuf):
            if not self._fill(time.monotonic() + BYTE_TIMEOUT):
                return EOF
        b = self.ibuf[self.ip]
        self.ip += 1
        return b

    def getbytes(self, n):
        out = bytearray()
        if self.errno == DRIVER_SUCCESS:
            while len(out) < n:
                if self.ip >= len(self.ibuf):
                    # the second restarts whenever bytes arrive (usb.c getbytes)
                    if not self._fill(time.monotonic() + BYTE_TIMEOUT):
                        break
                take = self.ibuf[self.ip:self.ip + (n - len(out))]
                self.ip += len(take)
                out += take
        return bytes(out) + bytes(n - len(out))

    # --- output -------------------------------------------------------------

    def sendb(self, b):
        if len(self.obuf) >= OBUF_SIZE:
            self.errno = self.flush()
            if self.errno != DRIVER_SUCCESS:
                return
        self.obuf.append(b & 0xff)

    def sendbytes(self, data):
        self.obuf += data
        if len(self.obuf) > OBUF_SIZE:
            self.errno = self.flush()

    def flush(self):
        if self.obuf and self.errno == DRIVER_SUCCESS:
            data, self.obuf = bytes(self.obuf), bytearray()
            try:
                self.dev.write(data)
            except UsbGone as exc:
                self._fail(exc)
                return DRIVER_ENODEV
            except UsbIOError as exc:
                self._fail(exc)
                return DRIVER_EIO
        return self.errno

    def done(self):
        return self.errno

    # --- flow ---------------------------------------------------------------

    def _event_char(self, ec):
        if ec != self.last_ec:
            try:
                self.dev.set_event_char(max(ec, 0), ec >= 0)
            except (UsbGone, UsbIOError):
                pass
            self.last_ec = ec

    def turn(self, m):
        """The FTDI sends its buffer at once when this byte arrives (-1: off)."""
        if self.dev is not None:
            self._event_char(m)

    def clean(self):
        try:
            self.dev.purge()
        except (UsbGone, UsbIOError):
            pass
        self.ibuf, self.ip = b"", 0
        self.obuf = bytearray()
        return self.timeout_expired

    def wait(self, ec):
        if not self.inited:
            return DRIVER_ENODEV
        self._event_char(ec)
        self.errno = DRIVER_SUCCESS
        if self.ip >= len(self.ibuf):
            if not self._fill(None):
                return self.errno if self.errno != DRIVER_SUCCESS else DRIVER_EIO
        self.timeout_expired = False
        b = self.ibuf[self.ip]
        self.ip += 1
        return b

    def shutdown(self):
        if self.dev is not None:
            if self.inited:
                try:
                    self.dev.purge()
                except (UsbGone, UsbIOError):
                    pass
            self.dev.close()
            self.dev = None
        self.inited = False
