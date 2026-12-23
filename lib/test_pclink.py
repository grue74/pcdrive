#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for pclink.py, the PCLink (IDE64 ideservd) front end of the PC Drive server.

Two kinds of test:

- Differential: the same scripted C64 session runs against the stock ideservd
  (`-m vice`, which connects to us as a TCP client) and against pclink.py, each
  on its own identical copy of a fixture folder. Every reply must match byte
  for byte; only the identify text (status 73) is normalised. Afterwards both
  fixture copies must hold the same files.
  - Windows: set PCLINK_IDESERVD to ideservd.exe. The two-partition case maps two
    fixture folders to free drive letters with `subst`, because stock ideservd
    only offers drive letters as several partitions.
  - Linux: set PCLINK_IDESERVD to an ideservd built from the 0.35i source.
- Stand-alone: pclink.py against the scripted C64 only (no ideservd), so it
  runs anywhere: name conversion, path escapes, read-only shares, reconnects,
  and the --pclink option of pcdrive_server.py.

    python test_pclink.py            run everything that can run here
    python test_pclink.py -v Differential   only the comparison with ideservd
"""

import errno
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hostattrs  # noqa: E402
import pclink  # noqa: E402
from pclink_c64 import C64Link, LinkError  # noqa: E402

WINDOWS = os.name == "nt"
HERE = os.path.dirname(os.path.abspath(__file__))
STOCK_TEXT = b"IDESERV 0.35I PCLINK"


def ideservd_path():
    path = os.environ.get("PCLINK_IDESERVD")
    if path:
        return os.path.expanduser(path)
    return None


# --------------------------------------------------------------------------
# Fixture
# --------------------------------------------------------------------------

WINTER = time.mktime((2024, 1, 15, 12, 34, 56, 0, 0, -1))
SUMMER = time.mktime((2024, 7, 15, 8, 9, 10, 0, 0, -1))


def _data(n, seed):
    return bytes((i * seed + (i >> 8)) & 0xff for i in range(n))


FIX_DIRS = ["sub", "sub/deeper", "rawdir", "rawdir/Sub Dir", "Folder.With.Dots", "emptydir",
            "fulldir", "case", "share1", "share1/inner", "share2", "share2/sub"]
FIX_FILES = [
    ("hello.prg", b"\x01\x08" + b"HELLO WORLD! " * 3),
    ("big.prg", _data(1300, 7)),
    ("notes.seq", b"SOME NOTES\r" * 20),
    ("P\u00e4rsik.prg", b"\x01\x08umlaut"),
    ("Parsik.prg", b"\x01\x08plain"),
    ("\u65e5\u672c.d64", _data(683, 3)),
    ("longfilename_with_x.prg", b"underscore"),
    ("longfilename-with-x.prg", b"dash"),
    ("longfilename with x.prg", b"space"),
    ("A Very Long File Name For Testing.prg", b"long"),
    ("noext", b"no extension"),
    ("x.a", b"one char type"),
    ("readonly.prg", b"read only"),
    ("hidden.prg", b"hidden on windows"),
    ("scratchme.prg", b"1"),
    ("scratch2.prg", b"2"),
    ("scratch3.seq", b"3"),
    ("sub/inner.prg", b"\x01\x08inner"),
    ("sub/deeper/deep.prg", b"\x01\x08deep"),
    ("rawdir/a.prg", _data(300, 5)),
    ("rawdir/b.seq", b"summer"),
    ("Folder.With.Dots/file.prg", b"dots"),
    ("fulldir/keep.prg", b"keep"),
    ("case/Case.prg", b"Case"),
    ("case/case.prg", b"case"),
    ("share1/one.prg", b"\x01\x08share one"),
    ("share1/inner/in1.prg", b"inner one"),
    ("share2/two.prg", b"\x01\x08share two"),
    ("share2/sub/in2.prg", b"inner two"),
]


def _set_case_sensitive(path):
    if WINDOWS:
        subprocess.run(["fsutil.exe", "file", "setCaseSensitiveInfo", path, "enable"],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _set_hidden(path):
    if WINDOWS:
        import ctypes
        ctypes.windll.kernel32.SetFileAttributesW(path, 0x02)


def build_fixture(root):
    """Builds the fixture folder; two calls give identical trees (mtimes included)."""
    os.makedirs(root, exist_ok=True)
    for d in FIX_DIRS:
        os.makedirs(os.path.join(root, d))
        if d == "case":
            _set_case_sensitive(os.path.join(root, d))
    for rel, data in FIX_FILES:
        with open(os.path.join(root, rel), "wb") as f:
            f.write(data)
    for rel, _ in FIX_FILES:
        p = os.path.join(root, rel)
        t = SUMMER if rel == "rawdir/b.seq" else WINTER
        os.utime(p, (t, t))
    os.chmod(os.path.join(root, "readonly.prg"), stat.S_IREAD)
    _set_hidden(os.path.join(root, "hidden.prg"))
    for d in sorted(FIX_DIRS, key=lambda d: -d.count("/")):
        os.utime(os.path.join(root, d), (WINTER, WINTER))
    return root


def remove_tree(root):
    def onerror(func, path, _):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    shutil.rmtree(root, onerror=onerror)


def tree_contents(root):
    """(relative path, None for folders or the file bytes), sorted."""
    out = []
    for base, dirs, files in os.walk(root):
        for d in dirs:
            out.append((os.path.relpath(os.path.join(base, d), root), None))
        for f in files:
            p = os.path.join(base, f)
            with open(p, "rb") as fh:
                out.append((os.path.relpath(p, root), fh.read()))
    return sorted(out)


# --------------------------------------------------------------------------
# Servers under test
# --------------------------------------------------------------------------

class Listener:
    """The C64 end: a TCP server the PCLink server connects to."""

    def __init__(self, port=0):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if not WINDOWS:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(2)
        self.port = self.sock.getsockname()[1]

    def accept(self, timeout=20):
        self.sock.settimeout(timeout)
        conn, _ = self.sock.accept()
        conn.settimeout(None)
        return C64Link(conn)

    def close(self):
        self.sock.close()


def stock_port_listener():
    """A listener on a port stock ideservd can reach.

    -N is stored in an unsigned char, so only ports 1..255 (or the default 64245)
    can be given. Windows lets anyone bind those; elsewhere 64245 is used.
    """
    candidates = range(200, 256) if WINDOWS else [pclink.DEFAULT_PORT]
    for port in candidates:
        try:
            return Listener(port)
        except OSError:
            continue
    raise unittest.SkipTest("no free port for ideservd")


class StockServer:
    def __init__(self, exe, port, root=None, cwd=None):
        self.exe = exe
        self.port = port
        self.root = root
        self.cwd = cwd
        self.proc = None
        self.logfile = None

    def start(self):
        fd, self.logfile = tempfile.mkstemp(prefix="ideservd-", suffix=".log")
        os.close(fd)
        args = [self.exe, "-m", "vice", "-v", "-i", "127.0.0.1", "-l", self.logfile]
        if self.port != pclink.DEFAULT_PORT:
            args += ["-N", str(self.port)]
        if self.root:
            args += ["-r", self.root]
        env = dict(os.environ)
        if WINDOWS:
            args.append("-b")  # no window, just the tray icon
        else:
            env["LANG"] = env["LC_ALL"] = "C.UTF-8"
        self.proc = subprocess.Popen(args, cwd=self.cwd or self.root, env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop(self):
        if self.proc is not None:
            self.proc.kill()  # only the process this harness started
            self.proc.wait()
            self.proc = None
        if self.logfile:
            try:
                os.remove(self.logfile)
            except OSError:
                pass


class PyServer:
    def __init__(self, partitions, port, follow_links=False, stock_header=False):
        self.partitions = partitions
        self.port = port
        self.follow_links = follow_links
        self.stock_header = stock_header  # blank listing headers, as ideservd sends them
        self.stop_event = threading.Event()
        self.thread = None
        self.log_lines = []

    def log(self, level, text):
        self.log_lines.append(text)

    def start(self):
        server = pclink.PCLinkServer(self.partitions, follow_links=self.follow_links, log=self.log)
        server.folder_titles = not self.stock_header
        server.extended = not self.stock_header  # ideservd's command set only
        driver = pclink.ViceDriver("127.0.0.1", self.port, log=self.log, stop=self.stop_event)
        self.thread = threading.Thread(target=pclink.run_link, args=(server, driver, self.stop_event),
                                       daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(5)


def share(name, root):
    return types.SimpleNamespace(name=name, root=root)


def single_partitions(root, writable=True):
    # "partition 1" converts to the same bytes as ideservd's "PARTITION 1"
    return pclink.partitions_from_shares([share("partition 1", root)], writable)


# --------------------------------------------------------------------------
# Transcripts
# --------------------------------------------------------------------------

class Recorder:
    """Runs script steps on a C64Link and keeps (label, reply) pairs."""

    def __init__(self, link, listener):
        self.link = link
        self.listener = listener
        self.steps = []

    def do(self, label, op, *args, **kw):
        try:
            reply = getattr(self.link, op)(*args, **kw)
        except LinkError as exc:
            reply = b"<" + str(exc).encode("ascii", "replace") + b">"
        reply += self.link.quiet(0.02)
        self.steps.append((label, reply))
        return reply

    def raw(self, label, data, wait=0.3):
        """Sends bytes that get no reply (bad frames, unknown commands)."""
        self.link.send(data)
        self.steps.append((label, self.link.quiet(wait)))

    def reconnect(self, label):
        self.link.close()
        self.link = self.listener.accept()
        self.steps.append((label, b""))

    # short forms
    def status(self, label, cmd=b"", **kw):
        return self.do(label, "status", cmd, **kw)

    def dir(self, label, name=b"$", channel=0, **kw):
        return self.do(label, "load", channel, name, **kw)

    def load(self, label, name, channel=0, **kw):
        return self.do(label, "load", channel, name, **kw)


def run_script(server, listener, script):
    server.start()
    try:
        link = listener.accept()
        rec = Recorder(link, listener)
        script(rec)
        rec.link.close()
    finally:
        server.stop()
    return rec.steps


def normalise_stock(steps):
    return [(label, reply.replace(STOCK_TEXT, pclink.DOS_VERSION_TEXT)) for label, reply in steps]


def describe(a, b):
    """A short account of where two replies differ."""
    i = next((k for k in range(min(len(a), len(b))) if a[k] != b[k]), min(len(a), len(b)))
    lo = max(0, i - 16)
    return "lengths %d/%d, first difference at %d\n  stock:  %s\n  pclink: %s" % (
        len(a), len(b), i, a[lo:i + 32].hex(" "), b[lo:i + 32].hex(" "))


# --------------------------------------------------------------------------
# Scripts
# --------------------------------------------------------------------------

def P(text):
    """A name as the C64 types it: ASCII letters are PETSCII lowercase codes."""
    return text.encode("latin-1")


def script_single(t):
    """One partition (ideservd -r), writable: most of the protocol."""
    big = bytes((i * 13 + 1) & 0xff for i in range(1300))
    t.status("status at start")
    t.status("UI identify", b"UI")
    t.status("U9 identify", b"U9")
    t.status("I initialize", b"I")
    t.status("V validate", b"V")
    t.status("M-R memory read", b"M-R\x04\x80\x10")
    t.status("unknown command X", b"X")

    # listings before anything is written (raw ones carry timestamps)
    t.dir("$ root")
    t.dir("$ raw root ch2", b"$", 2)
    t.dir("$ raw rawdir ch3", b"$/RAWDIR/:*", 3)
    t.dir("$:H* pattern", b"$:H*")
    t.dir("$:*=S type pattern", b"$:*=S")
    t.dir("$:*=PRG type pattern", b"$:*=PRG")
    t.dir("$:L?NG* pattern", b"$:L?NG*")
    t.dir("$ on channel 1", b"$", 1)
    t.dir("$//SUB/: path", b"$//SUB/:*")
    t.dir("$ missing path", b"$//NOSUCH/:*")
    t.dir("$=P partitions", b"$=P")
    t.dir("$1 partition 1", b"$1")
    t.dir("$2 no partition 2", b"$2")
    t.dir("$=P CRC", b"$=P", crc=True)
    t.do("compat $", "cload", 0, b"$")
    t.do("compat $ raw ch2", "cload", 2, b"$", 100)
    t.do("compat $=P", "cload", 0, b"$=P")

    # loading
    t.load("load HELLO", b"HELLO")
    t.load("load BIG ch2", b"BIG,P", 2)
    t.load("load H*", b"H*")
    t.load("load HELLO CRC", b"HELLO", crc=True)
    t.load("load NOSUCH", b"NOSUCH")
    t.status("status after normal not found")
    t.load("load DIR as file", b"SUB")
    t.load("load NOTES,S", b"NOTES,S")
    t.load("load NOTES,P wrong type", b"NOTES,P")
    t.load("load NOTES,X unknown type", b"NOTES,X")
    t.load("load shifted P-ARSIK (two names map here)", b"\xd0ARSIK")
    t.load("load japanese name", b"\xa4\xa4,D64")
    t.load("load LONGFIL*", b"LONGFIL*")
    t.load("load shortened name", b"LONGFILNAME\xd7ITH\xd8")
    t.load("load A Very... by pattern", b"\xc1\xd6RY*")
    t.load("load shortened exact", b"\xc1\xd6RY\xccG\xc6L\xceM\xc6RSTNG")
    t.load("load X (one-char type)", b"X")
    t.load("load X,A", b"X,A")
    t.load("load NOEXT", b"NOEXT")
    t.load("load HIDDEN", b"HIDDEN")
    t.load("load READONLY", b"READONLY")
    t.load("load 0:HELLO", b"0:HELLO")
    t.load("load 1:HELLO", b"1:HELLO")
    t.load("load 2:HELLO", b"2:HELLO")
    t.load("load //SUB/:INNER", b"//SUB/:INNER")
    t.load("load /SUB/DEEPER/:DEEP", b"/SUB/DEEPER/:DEEP")
    t.load("load //NOSUCH/:X", b"//NOSUCH/:X")
    t.load("load empty name", b"")
    t.do("read 2 sectors from offset", "open", 2, b"BIG")
    t.do("read sector at 0x000002", "read", 2, 2, 2)
    t.do("read sector at 0x000004 (past end)", "read", 2, 4, 1)
    t.do("read 0 sectors", "read", 2, 0, 0)
    t.do("write to read channel", "write", 2, 0, b"x")
    t.do("close ch2", "close_channel", 2)
    t.do("read closed channel", "read", 5, 0, 1)
    t.do("close never opened", "close_channel", 6)
    t.do("compat load HELLO", "cload", 0, b"HELLO")
    t.do("compat load BIG 500", "cload", 2, b"BIG,P,R", 500)
    t.do("compat load BIG CRC", "cload", 2, b"BIG", 254, True)
    t.do("compat load exact multiple", "cload", 2, b"HELLO", 41)
    t.do("compat open NOSUCH", "copen", 0, b"NOSUCH")
    t.status("status after compat not found")
    t.do("compat open ,P,M", "copen", 2, b"HELLO,P,M")
    t.status("status after compat mismatch")
    t.do("compat open empty", "copen", 2, b"")
    t.do("compat read unopened", "cread", 7, 10)
    t.do("compat write unopened", "cwrite", 7, b"abc")

    # names differing only in case
    t.status("CD:CASE", b"CD:CASE")
    t.dir("$ case folder")
    t.load("load CASE (host case.prg)", b"CASE")
    t.load("load shifted C-ASE (host Case.prg)", b"\xc3ASE")
    t.load("load all shifted (no such host name)", b"\xc3\xc1\xd3\xc5")  # pclink.py: Case.prg
    t.status("CD_ (parent)", b"CD_")

    # changing folders
    t.status("CD:SUB", b"CD:SUB")
    t.dir("$ in SUB")
    t.status("CD:DEEPER", b"CD:DEEPER")
    t.dir("$ in DEEPER")
    t.status("CD:.. ", b"CD:..")
    t.status("CD// root", b"CD//")
    t.status("CD/SUB/DEEPER/", b"CD/SUB/DEEPER/")
    t.dir("$ after CD path")
    t.status("CD:_", b"CD:_")
    t.status("CD:_ again", b"CD:_")
    t.status("CD:.. at root", b"CD:..")
    t.status("CD:_ at root", b"CD:_")
    t.dir("$ still root")
    t.status("CD:NOSUCH", b"CD:NOSUCH")
    t.status("CD:HELLO (a file)", b"CD:HELLO")
    t.status("CD no colon", b"CDSUB")
    t.status("CD:F* dotted folder", b"CD:\xc6*")
    t.dir("$ dotted folder")
    t.status("CD:..", b"CD:..")
    t.status("CD:2 partition 2", b"CD2:SUB")
    t.status("CD:. stays", b"CD:.")

    # saving, normal set
    t.do("save NEWFILE", "save", 1, b"NEWFILE", big)
    t.load("load NEWFILE back", b"NEWFILE")
    t.do("save NEWFILE again", "save", 1, b"NEWFILE", b"x")
    t.status("status after exists")
    t.do("save @:NEWFILE", "save", 1, b"@:NEWFILE", big[:600])
    t.load("load NEWFILE after @", b"NEWFILE")
    t.do("save shifted A<B", "save", 1, b"\xc1<B", b"angle")
    t.do("save DATA,S,W ch2", "save", 2, b"DATA,S,W", b"seq data" * 70)
    t.do("save CRC", "save", 1, b"CRCFILE", big, crc=True)
    t.do("save padded P", "save", 1, b"PADFILE", big[:700], pad=True)
    t.do("save into SUB", "save", 1, b"//SUB/:SAVED", b"in sub")
    t.do("save invalid name", "save", 1, b"BAD*NAME", b"x")
    t.do("save empty name", "save", 1, b"", b"x")
    t.do("save missing folder", "save", 1, b"//NOSUCH/:X", b"x")
    t.do("open NEWFILE,P,M", "open", 2, b"NEWFILE,P,M")
    t.do("modify sector at 2", "write", 2, 2, bytes(range(256)) * 2)
    t.do("close modified", "close_channel", 2, 1024)
    t.load("load modified", b"NEWFILE")
    t.do("open NEWFILE,P,A", "open", 3, b"NEWFILE,P,A")
    t.do("close A untouched", "close_channel", 3, 5)
    t.load("load after untouched A close", b"NEWFILE")
    t.dir("$ after saves")

    # saving, compat set
    t.do("compat save CSAVE", "csave", 1, b"CSAVE", big[:700], 300)
    t.do("compat load CSAVE", "cload", 0, b"CSAVE")
    t.do("compat save CSAVE again", "csave", 1, b"CSAVE", b"x")
    t.status("status after compat exists")
    t.do("compat append", "csave", 2, b"CSAVE,P,A", b"tail", 254)
    t.do("compat open ,P,A returns", "copen", 2, b"CSAVE,P,A")
    t.do("compat write appended", "cwrite", 2, b"more")
    t.do("compat close appended", "cclose", 2)
    t.do("compat load appended", "cload", 0, b"CSAVE")
    t.do("compat save CRC", "csave", 1, b"CCRC", big[:300], 100, True)
    t.do("compat save @:", "csave", 1, b"@:CSAVE", b"over")
    t.do("compat save invalid", "copen", 1, b"BAD?")
    t.status("status after compat invalid")

    # command channel commands
    t.status("MD:NEWDIR", b"MD:NEWDIR")
    t.status("MD:NEWDIR again", b"MD:NEWDIR")
    t.status("MD: empty", b"MD:")
    t.status("MD no colon", b"MDX")
    t.status("MD:BAD*", b"MD:BAD*")
    t.status("MD://SUB/:NESTED", b"MD://SUB/:NESTED")
    t.status("MD:HELLO,X (file exists)", b"MD:HELLO.PRG")
    t.status("S:SCRATCHME", b"S:SCRATCHME")
    t.status("S:NOSUCH", b"S:NOSUCH")
    t.status("S:SCR*", b"S:SCR*")
    t.status("S:READONLY", b"S:READONLY")
    t.status("S no colon", b"SX")
    t.status("S-8 is no scratch", b"S-8")
    t.status("RD:EMPTYDIR", b"RD:EMPTYDIR")
    t.status("RD:FULLDIR (not empty)", b"RD:FULLDIR")
    t.status("RD:NOSUCH", b"RD:NOSUCH")
    t.status("R:NEW=HELLO (no rename)", b"R:NEW=HELLO")
    t.status("R0:NEW=HELLO (no rename)", b"R0:NEW=HELLO")
    t.status("CP1", b"CP1")
    t.status("CP2", b"CP2")
    t.status("CP current", b"CP")
    t.status("C shift-P 1", b"C\xd0\x01")
    t.status("C shift-P 5", b"C\xd0\x05")
    t.status("status CRC", b"", crc=True)
    t.dir("$ after commands")

    # error channel over the compat set
    t.do("compat open ch15 with CD:SUB", "copen", 15, b"CD:SUB")
    t.do("compat read ch15", "cread", 15, 100)
    t.do("compat read ch15 again (reset to OK)", "cread", 15, 10)
    t.do("compat write ch15 CD//", "cwrite", 15, b"CD//\r")
    t.do("compat read ch15 after write", "cread", 15, 100)
    t.do("compat write ch15 M-R", "cwrite", 15, b"M-R\x00\x80\x08")
    t.do("compat read ch15 M-R", "cread", 15, 50)
    t.do("compat close ch15", "cclose", 15)

    # broken frames: no reply, the error channel says why
    t.raw("bad CRC on open", bytes((0xce, 0)) + b"HELLO\0" + bytes((0x12, 0x5a)))
    t.status("status after bad CRC")
    t.raw("bad frame byte", b"N\x00HELLO\x00\x00")
    t.status("status after bad frame")
    t.raw("unknown command byte", b"X")
    t.raw("NUL is skipped", b"\x00")
    t.status("status after unknown byte")
    t.raw("half a command (timeout)", b"N\x00HEL", wait=1.6)
    t.status("status after timeout")

    # state across a reconnect: channels reset, folder kept
    t.status("CD:SUB before reconnect", b"CD:SUB")
    t.do("open ch3 before reconnect", "open", 3, b"INNER")
    t.reconnect("reconnect")
    t.status("status after reconnect")
    t.do("read ch3 after reconnect", "read", 3, 0, 1)
    t.dir("$ after reconnect")
    t.status("CD// after reconnect", b"CD//")


def script_two_partitions(letters):
    """Two shares as drive-letter partitions (stock ideservd without -r). Read-only steps only."""
    a, b = letters
    pa = ("%d" % a).encode()
    pb = ("%d" % b).encode()

    def script(t):
        t.dir("$=P partitions", b"$=P")
        t.status("CP to share 1", b"CP" + pa)
        t.dir("$ share 1")
        t.load("load ONE", b"ONE")
        t.status("C shift-P to share 2", b"C\xd0" + bytes((b,)))
        t.dir("$ share 2")
        t.status("CD:SUB on share 2", b"CD:SUB")
        t.dir("$ share 2 SUB")
        t.status("CP back to share 1", b"CP" + pa)
        t.dir("$ share 1 again (root)")
        t.dir("$N share 2 by number (keeps SUB)", b"$" + pb)
        t.load("load N:IN2 on share 2", pb + b":IN2")
        t.load("load N//:TWO on share 2", pb + b"//:TWO")
        t.status("CD N:INNER on share 1 by number", b"CD" + pa + b":INNER")
        t.dir("$ share 1 INNER")
        t.status("CP99 illegal", b"CP99")
        t.status("CP current", b"CP")
        t.dir("$=P after switching", b"$=P")
        t.do("compat $=P", "cload", 0, b"$=P")
        t.dir("$27 no partition", b"$27")
    return script


# --------------------------------------------------------------------------
# Differential tests
# --------------------------------------------------------------------------

# Steps where pclink.py differs from stock ideservd on purpose.
# - Windows: compat open ",A" (append) uses fdopen(fd, "ab") on a descriptor opened
#   without O_APPEND; the UCRT then writes at offset 0, over the start of the file.
#   pclink.py appends, as the Linux build of ideservd does (glibc sets O_APPEND).
# - A name that matches no PC name exactly: ideservd says FILE NOT FOUND; pclink.py
#   takes the first name that matches with the case of letters ignored
#   (PCLinkServer.find_entry), here Case.prg for an all-capitals CASE.
KNOWN_DIFFERENCES = {"load all shifted (no such host name)"}
if WINDOWS:
    KNOWN_DIFFERENCES.add("compat load appended")


@unittest.skipUnless(ideservd_path(), "no stock ideservd (set PCLINK_IDESERVD)")
class Differential(unittest.TestCase):
    """The same session against stock ideservd and pclink.py, compared byte for byte."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pclink-diff-")

    def tearDown(self):
        remove_tree(self.tmp)

    def compare(self, stock, mine, known=()):
        stock = normalise_stock(stock)
        self.assertEqual([s[0] for s in stock], [m[0] for m in mine])
        for (label, a), (_, b) in zip(stock, mine):
            with self.subTest(step=label):
                if label in known:
                    self.assertNotEqual(a, b, "%s: known difference is gone" % label)
                else:
                    self.assertEqual(a, b, "%s: %s" % (label, describe(a, b)))

    def test_single_partition(self):
        exe = ideservd_path()
        fa = build_fixture(os.path.join(self.tmp, "stock"))
        fb = build_fixture(os.path.join(self.tmp, "mine"))
        lst = stock_port_listener()
        try:
            stock = run_script(StockServer(exe, lst.port, root=fa), lst, script_single)
            mine = run_script(PyServer(single_partitions(fb), lst.port, stock_header=True), lst,
                              script_single)
        finally:
            lst.close()
        report = os.environ.get("PCLINK_REPORT")
        if report:
            with open(report, "w", encoding="utf-8") as f:
                for (label, a), (_, b) in zip(normalise_stock(stock), mine):
                    f.write("%s %-45s %s\n" % ("==" if a == b else "!!", label, a.hex()))
        self.compare(stock, mine, KNOWN_DIFFERENCES)
        self.assertEqual(tree_contents(fa), tree_contents(fb))

    @unittest.skipUnless(WINDOWS, "drive-letter partitions are a Windows feature of ideservd")
    def test_two_partitions(self):
        import ctypes
        exe = ideservd_path()
        fix = build_fixture(os.path.join(self.tmp, "fix"))
        used = ctypes.windll.kernel32.GetLogicalDrives()
        free = [n for n in range(26, 3, -1) if not used & (1 << (n - 1))][:2]
        if len(free) < 2:
            self.skipTest("no free drive letters")
        free.sort()
        mapped = []
        try:
            for n, folder in zip(free, ("share1", "share2")):
                letter = chr(0x40 + n) + ":"
                subprocess.run(["subst", letter, os.path.join(fix, folder)], check=True)
                mapped.append(letter)
            drives = ctypes.windll.kernel32.GetLogicalDrives() & 0x3ffffff
            # partition.c / ideservd.c partition_init(): every drive letter is a partition
            parts = []
            default = 0
            bits = drives
            n = 1
            while bits:
                if bits & 1:
                    if default < 3:
                        default = n
                    parts.append(pclink.Partition(n, bytes((0x40 + n,)), chr(0x40 + n) + ":\\"))
                bits >>= 1
                n += 1
            script = script_two_partitions(free)
            lst = stock_port_listener()
            try:
                stock = run_script(StockServer(exe, lst.port, cwd=fix), lst, script)
                mine = run_script(PyServer(pclink.Partitions(parts, default), lst.port,
                                           stock_header=True), lst, script)
            finally:
                lst.close()
        finally:
            for letter in mapped:
                subprocess.run(["subst", letter, "/d"], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
        self.compare(stock, mine)


# --------------------------------------------------------------------------
# Stand-alone tests of pclink.py
# --------------------------------------------------------------------------

# Names as stock ideservd 0.35i shows them (recorded from its listings).
GOLDEN_NAMES = [
    ("hello.prg", b"HELLO", b"PRG"),
    ("P\u00e4rsik.prg", b"\xd0ARSIK", b"PRG"),
    ("Parsik.prg", b"\xd0ARSIK", b"PRG"),
    ("\u65e5\u672c.d64", b"\xa4\xa4", b"D64"),
    ("longfilename_with_x.prg", b"LONGFILNAME\xd7ITH\xd8", b"PRG"),
    ("longfilename-with-x.prg", b"LONGFILNAME\xd7ITH\xd8", b"PRG"),
    ("longfilename with x.prg", b"LONGFILNAME\xd7ITH\xd8", b"PRG"),
    ("A Very Long File Name For Testing.prg", b"\xc1\xd6RY\xccG\xc6L\xceM\xc6RSTNG", b"PRG"),
    ("noext", b"NOEXT", b""),
    ("x.a", b"X", b"A\xa0\xa0"),
    ("Case.prg", b"\xc3ASE", b"PRG"),
]


def petscii_of(host_name):
    name = host_name if WINDOWS else host_name.encode("utf-8")
    return pclink.host_to_petscii(name)


class Names(unittest.TestCase):
    def test_golden_names(self):
        for host, name, ftype in GOLDEN_NAMES:
            with self.subTest(host=host):
                self.assertEqual(pclink.fillname(petscii_of(host), False, b""), (name, ftype))

    def test_folder_names_keep_dots(self):
        self.assertEqual(pclink.fillname(petscii_of("Folder.With.Dots"), True, b"")[0],
                         b"\xc6OLDER.\xd7ITH.\xc4OTS")

    def test_round_trip_to_host(self):
        expect = "a\u2039b.prg" if WINDOWS else b"a<b.prg"
        self.assertEqual(pclink.petscii_to_host(pclink.convertc64name(b"A<B", b"PRG", pclink.NC_FORCEDOT)),
                         expect)
        # PETSCII has no path separators: / and \ come out as other characters
        host = pclink.petscii_to_host(b"A/B\\C")
        self.assertNotIn("/" if WINDOWS else b"/", host)
        self.assertNotIn("\\" if WINDOWS else b"\\", host)

    def test_convertfilename(self):
        self.assertEqual(pclink.convertfilename(b"0:FOO,S,W", 0x2c, b"*"), (b"FOO", b"SEQ", 0x57))
        self.assertEqual(pclink.convertfilename(b"FOO,W", 0x2c, b"*"), (b"FOO", b"SEQ", 0x57))
        self.assertEqual(pclink.convertfilename(b"FOO,W", 0x2c, b"PRG"), (b"FOO", b"PRG", 0x57))
        self.assertEqual(pclink.convertfilename(b"FOO,Q", 0x2c, b"*"), (b"FOO", b":", None))
        self.assertEqual(pclink.convertfilename(b"*=S", 0x3d, b"*"), (b"*", b"SEQ", None))
        self.assertEqual(pclink.convertfilename(b"ABCDEFGHIJKLMNOPQRS", 0x2c, None)[0], b"ABCDEFGHIJKLMNOP")

    def test_matchname(self):
        self.assertTrue(pclink.matchname(b"HELLO", b"H*"))
        self.assertTrue(pclink.matchname(b"HELLO", b"H?LLO"))
        self.assertTrue(pclink.matchname(b"HELLO", b"*LO"))
        self.assertFalse(pclink.matchname(b"HELLO", b"HELL"))
        self.assertFalse(pclink.matchname(b"", b"?"))

    @unittest.skipIf(WINDOWS, "POSIX byte names")
    def test_posix_bad_utf8_drops_a_character(self):
        # ideservd: an invalid byte also takes the character before it
        self.assertEqual(pclink.host_to_petscii(b"ab\xffc"), [0x41, 0x43])
        self.assertEqual(pclink.host_to_petscii(b"a\\u00e4b"), [0x41, 0x41, 0x42])


class Standalone(unittest.TestCase):
    """pclink.py against the scripted C64, without ideservd."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pclink-test-")
        self.root = build_fixture(os.path.join(self.tmp, "fix"))
        self.servers = []
        self.links = []
        self.listener = Listener()

    def tearDown(self):
        for link in self.links:
            link.close()
        for s in self.servers:
            s.stop()
        self.listener.close()
        remove_tree(self.tmp)

    def connect(self, writable=True, follow_links=False, partitions=None):
        srv = PyServer(partitions or single_partitions(self.root, writable), self.listener.port,
                       follow_links)
        srv.start()
        self.servers.append(srv)
        return self.accept()

    def accept(self):
        link = self.listener.accept()
        self.links.append(link)
        return link

    @staticmethod
    def text(reply):
        return reply[1:1 + reply[0]]

    def test_identify(self):
        c = self.connect()
        self.assertEqual(self.text(c.status()), b"73, " + pclink.DOS_VERSION_TEXT + b",000,000,000,000")
        self.assertEqual(self.text(c.status(b"I")), b"00, OK,000,000,000,000")
        self.assertEqual(self.text(c.status(b"R:A=B")), b"62, FILE NOT FOUND,000,000,000,000")
        self.assertEqual(self.text(c.status(b"X:A")), b"31, UNKNOWN COMMAND,000,000,000,000")

    def test_load_and_save(self):
        c = self.connect()
        r = c.load(0, b"HELLO")
        self.assertEqual(r[:2], b"\x80R")
        self.assertEqual(r[7:9], b"\x80\x5a")
        self.assertEqual(r[9:9 + 41], FIX_FILES[0][1])
        data = bytes(range(256)) * 5
        self.assertEqual(c.save(1, b"SAVED", data)[:2], b"\x80W")
        with open(os.path.join(self.root, "saved.prg"), "rb") as f:
            self.assertEqual(f.read(), data)
        # The close lines say how much moved, how long it took and how fast
        lines = self.servers[0].log_lines
        self.assertTrue(any(re.match(r"PCLink: loaded .*hello\.prg: 41 bytes in \d+\.\d\d s", l,
                                     re.I) for l in lines), lines)
        self.assertTrue(any(re.match(r"PCLink: saved .*saved\.prg: 1,280 bytes in \d+\.\d\d s", l,
                                     re.I) for l in lines), lines)

    def test_idedos_commands_on_pc_folders(self):
        """R, L and EH work on the PC's files and folders; R-H and CR are for
        IDE64 disks only."""
        c = self.connect()
        answers = [
            (b"R:HI=HELLO", b"00"),
            (b"R:HI,S=HI", b"00"),                  # hello.prg becomes hi.seq
            (b"R:NOTES=HI", b"63"),                 # notes.seq is there
            (b"R:X=NOTHERE", b"62"),
            (b"R:X*=HI", b"33"),
            (b"R/SUB/:MOVED=HI", b"00"),
            (b"R:OUT=/SUB/:INNER", b"00"),
            (b"R/SUB/DEEPER/:S2=SUB", b"39"),       # a folder into itself
            (b"R:SUB2,P=SUB", b"64"),
            (b"L:SCRATCHME", b"00"),
            (b"EH:SCRATCH2", b"00"),
            (b"R-H:NAME", b"31"),
            (b"CR:SUB", b"31"),
            (b"W-1", b"00"),
            (b"R:Y=SCRATCH3", b"26"),
            (b"MD:WP", b"26"),
            (b"W-0", b"00"),
            (b"MD:WP", b"00"),
        ]
        for cmd, want in answers:
            self.assertEqual(self.text(c.status(cmd))[:2], want, cmd)
        exists = lambda rel: os.path.exists(os.path.join(self.root, rel))
        self.assertTrue(exists("sub/moved.seq"))
        self.assertFalse(exists("hello.prg"))
        self.assertTrue(exists("out.prg"))
        self.assertFalse(exists("sub/inner.prg"))
        read_only, _ = hostattrs.host_attrs(os.path.join(self.root, "scratchme.prg"),
                                            os.stat(os.path.join(self.root, "scratchme.prg")))
        self.assertTrue(read_only)
        listed = c.load(0, b"$")
        self.assertNotIn(b'"SCRATCH2"', listed)       # hidden now
        self.assertIn(b'"SCRATCHME"', listed)
        # read-only: not scratched, as IDEDOS answers for a locked file
        self.assertEqual(self.text(c.status(b"S:SCRATCHME")),
                         b"01, FILES SCRATCHED,000,000,000,000")
        self.assertTrue(exists("scratchme.prg"))
        self.assertEqual(self.text(c.status(b"L:SCRATCHME"))[:2], b"00")
        self.assertEqual(self.text(c.status(b"S:SCRATCHME"))[:2], b"01")
        self.assertFalse(exists("scratchme.prg"))

    def test_locked_pc_folder(self):
        """L on a PC folder: nothing changes inside it until it's unlocked, as in a
        locked folder on IDEDOS's own disk."""
        c = self.connect()
        self.assertEqual(self.text(c.status(b"L:SUB"))[:2], b"00")
        for cmd in (b"MD/SUB/:X", b"R/SUB/:H2=HELLO", b"R:OUT=/SUB/:INNER", b"S/SUB/:INNER"):
            self.assertEqual(self.text(c.status(cmd))[:2], b"26", cmd)
        self.assertEqual(c.save(1, b"/SUB/:NEW", b"x")[0], 0x80 | pclink.ER_WRITE_PROTECT_ON)
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "sub"))),
                         ["deeper", "inner.prg"])
        self.assertEqual(self.text(c.status(b"L:SUB"))[:2], b"00")
        self.assertEqual(self.text(c.status(b"MD/SUB/:X"))[:2], b"00")

    def test_rename_keeps_a_disk_image_a_disk_image(self):
        with open(os.path.join(self.root, "game.d64"), "wb") as f:
            f.write(bytes(174848))
        c = self.connect()
        self.assertEqual(self.text(c.status(b"R:OTHER GAME=GAME"))[:2], b"00")
        self.assertTrue(os.path.exists(os.path.join(self.root, "other game.d64")))

    def test_partition_and_clock(self):
        c = self.connect()
        gp = self.text(c.status(b"G-P"))
        self.assertEqual(gp[:3], b"\x01\x00\x01")
        self.assertEqual(len(gp), 30)
        self.assertEqual(gp[-3:], b"\x00\xff\xff")
        self.assertEqual(self.text(c.status(b"G-P\x05"))[:3], b"\x00\x00\x00")
        self.assertRegex(self.text(c.status(b"T-RA")).decode("latin-1"),
                         r"^(SUN\.|MON\.|TUES|WED\.|THUR|FRI\.|SAT\.) "
                         r"\d\d/\d\d/\d\d \d\d:\d\d:\d\d [AP]M$")
        self.assertEqual(len(self.text(c.status(b"T-RD"))), 8)
        t = time.struct_time((2026, 12, 23, 18, 38, 43, 2, 357, 0))
        self.assertEqual(pclink.clock_text(0x41, t), b"WED. 12/23/26 06:38:43 PM")
        self.assertEqual(pclink.clock_text(0x42, t), b"\x03\x26\x12\x23\x06\x38\x43\x80")
        self.assertEqual(pclink.clock_text(0x44, t), bytes((3, 26, 12, 23, 6, 38, 43, 0x80)))

    def test_transfer_text(self):
        self.assertEqual(pclink.transfer_text(34567, 1.25), "34,567 bytes in 1.25 s, 27.0 KB/s")
        self.assertEqual(pclink.transfer_text(41, 0.001), "41 bytes in 0.00 s")

    def test_cd_cannot_leave_the_share(self):
        c = self.connect()
        for cmd in (b"CD:..", b"CD:_", b"CD//..", b"CD:../..", b"CD/../../"):
            c.status(cmd)
        r = c.load(0, b"$")
        self.assertIn(b'"HELLO"', r)
        # names with separators or dot-dot are only C64 names, never PC path parts
        c.status(b"MD:..")
        c.save(1, b"..", b"x")
        c.save(1, b"\\X", b"x")
        names = set(os.listdir(os.path.dirname(self.root)))
        self.assertEqual(names, {"fix"})

    def test_names_with_capitals(self):
        """GAMES typed on the capital-letter screen finds the PC folder Games."""
        os.makedirs(os.path.join(self.root, "Games", "Shooters"))
        with open(os.path.join(self.root, "Games", "Shooters", "Uridium.prg"), "wb") as f:
            f.write(b"\x01\x08uridium")
        c = self.connect()
        self.assertEqual(self.text(c.status(b"CD:GAMES")), b"00, OK,000,000,000,000")
        r = c.load(0, b"SHOOTERS/URIDIUM")
        self.assertEqual(r[:2], b"\x80R")
        self.assertIn(b"uridium", r)
        self.assertEqual(self.text(c.status(b"CD:_")), b"00, OK,000,000,000,000")
        self.assertIn(b"uridium", c.load(0, b"GAMES/SHOOTERS/U*"))
        # the name as the listing shows it still works
        self.assertEqual(self.text(c.status(b"CD:\xc7AMES/\xd3HOOTERS")), b"00, OK,000,000,000,000")
        # an exact match comes first: the folder "case" has both Case.prg and case.prg
        self.assertEqual(self.text(c.status(b"CD//CASE")), b"00, OK,000,000,000,000")
        self.assertIn(b"case", c.load(0, b"CASE"))
        self.assertIn(b"Case", c.load(0, b"\xc3ASE"))
        self.assertEqual(c.load(0, b"CASE2")[0], 0x80 | pclink.ER_FILE_NOT_FOUND)

    def test_listing_header_names_the_folder(self):
        c = self.connect()
        top = b'"PARTITION 1     " ' + pclink.SYSTEMNAME
        self.assertIn(top, c.load(0, b"$"))
        self.assertEqual(self.text(c.status(b"CD:SUB")), b"00, OK,000,000,000,000")
        self.assertIn(b'"SUB             " ' + pclink.SYSTEMNAME, c.load(0, b"$"))
        self.assertIn(b'"DEEPER          " ' + pclink.SYSTEMNAME, c.load(0, b"$:DEEPER/*"))
        self.assertIn(top, c.load(0, b"$//"))

    def test_read_only_share(self):
        c = self.connect(writable=False)
        r = c.open(1, b"NEW")
        self.assertEqual(r[0], 0x80 | pclink.ER_WRITE_PROTECT_ON)
        for cmd in (b"MD:X", b"S:HELLO", b"RD:EMPTYDIR"):
            self.assertEqual(self.text(c.status(cmd))[:20], b"26, WRITE PROTECT ON", cmd)
        self.assertEqual(c.copen(1, b"NEW2"), b"\x06")
        self.assertEqual(c.open(2, b"HELLO,P,M")[0], 0x80 | pclink.ER_WRITE_PROTECT_ON)
        self.assertTrue(os.path.exists(os.path.join(self.root, "hello.prg")))
        self.assertTrue(c.load(0, b"HELLO")[:1] == b"\x80")
        listing = c.load(0, b"$")
        self.assertIn(b'"HELLO"            PRG<', listing)

    @unittest.skipIf(WINDOWS, "symbolic links need privileges on Windows")
    def test_links_out_of_the_share(self):
        outside = os.path.join(self.tmp, "outside")
        os.mkdir(outside)
        with open(os.path.join(outside, "secret.prg"), "wb") as f:
            f.write(b"secret")
        os.symlink(outside, os.path.join(self.root, "outdir"))
        os.symlink(os.path.join(outside, "secret.prg"), os.path.join(self.root, "trap.prg"))
        c = self.connect()
        listing = c.load(0, b"$")
        self.assertNotIn(b"OUTDIR", listing)
        self.assertNotIn(b"TRAP", listing)
        self.assertEqual(self.text(c.status(b"CD:OUTDIR"))[:2], b"39")
        # the overwrite form would follow the link; the name is hidden and the open refused
        c.save(1, b"@:TRAP", b"pwned")
        with open(os.path.join(outside, "secret.prg"), "rb") as f:
            self.assertEqual(f.read(), b"secret")

    def test_reconnect_resets_channels_keeps_folder(self):
        c = self.connect()
        c.status(b"CD:SUB")
        c.open(2, b"INNER")
        c.close()
        c = self.accept()
        self.assertEqual(self.text(c.status())[:3], b"73,")
        self.assertEqual(c.read(2, 0, 1)[0], 0x80 | pclink.ER_NO_CHANNEL)
        self.assertIn(b'"INNER"', c.load(0, b"$"))

    def test_two_shares_are_two_partitions(self):
        parts = pclink.partitions_from_shares(
            [share("games", os.path.join(self.root, "share1")),
             share("work", os.path.join(self.root, "share2"))], True)
        c = self.connect(partitions=parts)
        listing = c.load(0, b"$=P")
        self.assertIn(b'"GAMES"', listing)
        self.assertIn(b'"WORK"', listing)
        self.assertEqual(self.text(c.status(b"CP2"))[:22], b"02, PARTITION SELECTED")
        self.assertIn(b'"TWO"', c.load(0, b"$"))
        self.assertIn(b'"ONE"', c.load(0, b"$1"))
        self.assertEqual(c.load(0, b"1:ONE")[:1], b"\x80")
        self.assertEqual(self.text(c.status(b"CP3"))[:2], b"77")

    def test_writable_per_share(self):
        # A share's own writable wins over the one for all; None takes that one
        def part(writable):
            s = share("work", os.path.join(self.root, "share2"))
            s.writable = writable
            return s
        for own, default, expect in ((True, False, True), (False, True, False),
                                     (None, True, True), (None, False, False)):
            parts = pclink.partitions_from_shares([part(own)], default)
            self.assertEqual(parts.get(1).writable, expect, (own, default))
        parts = pclink.partitions_from_shares(
            [share("games", os.path.join(self.root, "share1")), part(True)], False)
        c = self.connect(partitions=parts)
        self.assertEqual(self.text(c.status(b"MD1:X"))[:20], b"26, WRITE PROTECT ON")
        self.assertEqual(self.text(c.status(b"MD2:X"))[:2], b"00")
        self.assertTrue(os.path.isdir(os.path.join(self.root, "share2", "x")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "share1", "x")))

    def test_parse_target(self):
        self.assertEqual(pclink.parse_target("u64"), ("u64", 64245))
        self.assertEqual(pclink.parse_target("192.168.0.64:6400"), ("192.168.0.64", 6400))
        self.assertEqual(pclink.parse_target("[::1]:99"), ("::1", 99))
        with self.assertRaises(ValueError):
            pclink.parse_target(":5")


class ServerOption(unittest.TestCase):
    """pcdrive_server.py --pclink HOST:PORT --no-pcdrive."""

    def test_pclink_option(self):
        tmp = tempfile.mkdtemp(prefix="pclink-opt-")
        lst = Listener()
        proc = None
        try:
            root = build_fixture(os.path.join(tmp, "fix"))
            proc = subprocess.Popen(
                [sys.executable, os.path.join(HERE, "pcdrive_server.py"), "--no-pcdrive", "-w",
                 "--pclink", "127.0.0.1:%d" % lst.port, "games=" + root],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            c = lst.accept()
            self.assertEqual(c.status()[1:4], b"73,")
            self.assertIn(b'"HELLO"', c.load(0, b"$"))
            self.assertIn(b'"GAMES"', c.load(0, b"$=P"))
            c.close()
        finally:
            if proc:
                proc.kill()
                proc.wait()
            lst.close()
            remove_tree(tmp)


if __name__ == "__main__":
    unittest.main()
