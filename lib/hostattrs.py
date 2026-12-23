# SPDX-License-Identifier: GPL-2.0-or-later
"""Read-only ("locked") and hidden flags of PC files and folders, the same for
the PC Drive server (Ultimates) and the PCLink front end (IDE64).

The Ultimate expects FAT behaviour: a read-only ("locked") file or folder can't be
deleted, a read-only folder still takes new files, and any entry can be hidden.
Windows has all of that in its file attributes. Elsewhere a file's read-only flag is
its write permission, and macOS has a hidden flag; what the OS can't express (a
read-only folder, hidden on Linux) is kept in a small file in the folder, SIDECAR,
which is never listed and can't be opened or created by a client.
"""

import errno
import json
import os
import stat as stat_mod
import sys
import threading

WINDOWS = os.name == "nt"

SIDECAR = ".pcdrive_attrs"
MACOS = sys.platform == "darwin"
WIN_READONLY = 0x1
WIN_HIDDEN = 0x2
_sidecar_lock = threading.Lock()


def sidecar_load(folder):
    """{host name: flags}, flags a string of 'R' (read-only) and 'H' (hidden)."""
    if WINDOWS:
        return {}
    try:
        with open(os.path.join(folder, SIDECAR), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _sidecar_store(folder, data):
    path = os.path.join(folder, SIDECAR)
    data = {k: v for k, v in data.items() if v}
    if not data:
        if os.path.exists(path):
            os.remove(path)
        return
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, path)


def sidecar_flag(folder, name, flag, on):
    with _sidecar_lock:
        data = sidecar_load(folder)
        flags = data.get(name, "").replace(flag, "")
        data[name] = flags + flag if on else flags
        _sidecar_store(folder, data)


def sidecar_move(src_folder, src_name, dst_folder, dst_name):
    """Carries an entry's flags along with a rename, or drops them (dst_folder None)."""
    if WINDOWS:
        return
    with _sidecar_lock:
        data = sidecar_load(src_folder)
        flags = data.pop(src_name, "")
        if not flags and dst_folder is None:
            return
        _sidecar_store(src_folder, data)
        if dst_folder is not None and flags:
            data = sidecar_load(dst_folder)
            data[dst_name] = flags
            _sidecar_store(dst_folder, data)


def host_attrs(path, st, sidecar=None):
    """(read_only, hidden) of a host entry; sidecar is its folder's sidecar_load()."""
    name = os.path.basename(path)
    if WINDOWS:
        fa = getattr(st, "st_file_attributes", 0)
        return bool(fa & WIN_READONLY), bool(fa & WIN_HIDDEN) or name.startswith(".")
    read_only = not stat_mod.S_ISDIR(st.st_mode) and not (st.st_mode & stat_mod.S_IWUSR)
    hidden = name.startswith(".") or bool(getattr(st, "st_flags", 0) & getattr(stat_mod, "UF_HIDDEN", 0))
    if sidecar is None:
        sidecar = sidecar_load(os.path.dirname(path))
    flags = sidecar.get(name, "")
    return read_only or "R" in flags, hidden or "H" in flags


def set_host_attrs(path, read_only=None, hidden=None):
    """Sets the attributes that are not None."""
    if WINDOWS:
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.GetFileAttributesW.restype = ctypes.c_uint32
        fa = k32.GetFileAttributesW(path)
        if fa == 0xFFFFFFFF:
            raise OSError(errno.EIO, "cannot read attributes")
        for value, bit in ((read_only, WIN_READONLY), (hidden, WIN_HIDDEN)):
            if value is not None:
                fa = (fa | bit) if value else (fa & ~bit)
        if not k32.SetFileAttributesW(path, fa):
            raise OSError(errno.EACCES, "cannot set attributes")
        return
    folder, name = os.path.split(path)
    is_dir = os.path.isdir(path)
    if read_only is not None:
        if is_dir:
            sidecar_flag(folder, name, "R", read_only)
        else:
            mode = os.stat(path).st_mode
            if read_only:
                mode &= ~(stat_mod.S_IWUSR | stat_mod.S_IWGRP | stat_mod.S_IWOTH)
            else:
                mode |= stat_mod.S_IWUSR
            os.chmod(path, stat_mod.S_IMODE(mode))
    if hidden is not None:
        if MACOS and hasattr(os, "chflags"):
            flags = os.stat(path).st_flags
            os.chflags(path, (flags | stat_mod.UF_HIDDEN) if hidden else (flags & ~stat_mod.UF_HIDDEN))
        else:
            sidecar_flag(folder, name, "H", hidden)
