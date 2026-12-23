# SPDX-License-Identifier: GPL-2.0-or-later
"""Runs IDEDOS's CFSfsck 0.08b in VICE on a CFS disk, to cross-check cfs_fsck.py.

Needs an x64sc with the monitor's keymatrix command (VICE 3.10 builds from late
2026 on; keys go in only through the keyboard matrix), an IDEDOS cartridge and
cfsfsck8b,prg from the IDEDOS utilities zip. Set where they are:

    VICE=.../x64sc.exe  IDEDOS_CRT=.../idedos.crt  CFSFSCK=".../cfsfsck8b,prg"

    python -I vdrive.py start DISK.hdd      start VICE with IDEDOS + the disk, run CFSfsck
    python -I vdrive.py shot NAME.png       screenshot of the C64 screen
    python -I vdrive.py keys TEXT [...]     press keys: letters/digits, or names like
                                            RETURN SPACE F1 SHIFT+X
    python -I vdrive.py run SECONDS         let it run (warp) before the next step
    python -I vdrive.py quit
    python -I vdrive.py auto DISK.hdd LOG.txt   the whole run: drive 0, not floppy,
                                            partition 1, every question answered with
                                            I)gnore (else the first option that isn't
                                            A)bort), the screen text logged

Set PREFER to the answers to choose first, e.g. PREFER=T (T)runcate a looping
folder: I)gnore walks the loop for ever). Only on copies: CFSfsck repairs disks.
"""
import os
import re
import socket
import subprocess
import sys
import time

class Monitor:
    """VICE's text remote monitor: one command, its reply up to the prompt."""
    PROMPT = re.compile(r"\(C:\$[0-9a-f]{4}\) $", re.I)

    def __init__(self, port):
        for _ in range(100):
            try:
                self.s = socket.create_connection(("127.0.0.1", port), timeout=2)
                break
            except OSError:
                time.sleep(0.2)
        else:
            raise RuntimeError("no connection to the VICE monitor")

    def cmd(self, c, limit=30.0):
        self.s.sendall((c + "\n").encode())
        if c.split()[0] in ("x", "g", "quit"):
            return ""
        data = ""
        start = time.time()
        self.s.settimeout(0.05)
        while time.time() - start < limit:
            try:
                chunk = self.s.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            data += chunk.decode("latin-1")
            if self.PROMPT.search(data):
                break
        return data

    def stop(self):
        """Enter the monitor; VICE prints a prompt of its own first, so read on to the
        reply of "r" and the prompt after it."""
        self.s.sendall(b"r\n")
        data = ""
        start = time.time()
        self.s.settimeout(0.05)
        while time.time() - start < 30:
            try:
                data += self.s.recv(65536).decode("latin-1")
            except socket.timeout:
                continue
            if re.search(r"\.;[0-9a-f]{4} [^\n]*\n\s*\(C:\$[0-9a-f]{4}\) $", data, re.I):
                break
        return data

HERE = os.getcwd()  # vice.log goes here
VICE = os.environ.get("VICE", "x64sc")
PORT = 6512  # 6510, VICE's default, is the PC Drive server's
CRT = os.environ.get("IDEDOS_CRT", "idedos.crt")
FSCK = os.path.abspath(os.environ.get("CFSFSCK", "cfsfsck8b,prg"))

# C64 keyboard matrix (VICE's row = CIA1 port A line, column = port B bit)
MATRIX = {
    "DEL": (0, 0), "RETURN": (0, 1), "RIGHT": (0, 2), "F7": (0, 3), "F1": (0, 4), "F3": (0, 5),
    "F5": (0, 6), "DOWN": (0, 7),
    "3": (1, 0), "W": (1, 1), "A": (1, 2), "4": (1, 3), "Z": (1, 4), "S": (1, 5), "E": (1, 6),
    "SHIFT": (1, 7),
    "5": (2, 0), "R": (2, 1), "D": (2, 2), "6": (2, 3), "C": (2, 4), "F": (2, 5), "T": (2, 6),
    "X": (2, 7),
    "7": (3, 0), "Y": (3, 1), "G": (3, 2), "8": (3, 3), "B": (3, 4), "H": (3, 5), "U": (3, 6),
    "V": (3, 7),
    "9": (4, 0), "I": (4, 1), "J": (4, 2), "0": (4, 3), "M": (4, 4), "K": (4, 5), "O": (4, 6),
    "N": (4, 7),
    "+": (5, 0), "P": (5, 1), "L": (5, 2), "-": (5, 3), ".": (5, 4), ":": (5, 5), "@": (5, 6),
    ",": (5, 7),
    "POUND": (6, 0), "*": (6, 1), ";": (6, 2), "HOME": (6, 3), "RSHIFT": (6, 4), "=": (6, 5),
    "UPARROW": (6, 6), "/": (6, 7),
    "1": (7, 0), "LEFTARROW": (7, 1), "CTRL": (7, 2), "2": (7, 3), "SPACE": (7, 4), "C=": (7, 5),
    "Q": (7, 6), "STOP": (7, 7),
}


def screen_text(m):
    """The 25 lines of the text screen ($0400), screen codes turned into ASCII."""
    out = m.cmd("m 0400 07e7")
    data = bytearray(1000)
    row = re.compile(r"^>C:([0-9a-fA-F]{4})((?:\s+[0-9a-fA-F]{2}(?=\s))+)")
    for line in out.splitlines():
        hit = row.match(line.strip() + " ")
        if not hit:
            continue
        at = int(hit.group(1), 16) - 0x400
        values = bytes(int(x, 16) for x in hit.group(2).split())
        data[at:at + len(values)] = values
    data = data[:1000]
    chars = []
    for b in data:
        b &= 0x7F  # reverse video off
        if b == 0:
            chars.append("@")
        elif 1 <= b <= 26:
            chars.append(chr(b + 96))
        elif 32 <= b <= 63:
            chars.append(chr(b))
        elif 65 <= b <= 90:
            chars.append(chr(b))
        else:
            chars.append(" ")
    s = "".join(chars)
    return [s[i:i + 40].rstrip() for i in range(0, 1000, 40)]


def answer_for(line):
    """The key for a question line such as 'a)bort i)gnore r)emove ?'."""
    opts = [w[0].lower() for w in line.replace("?", " ").split() if ")" in w]
    for o in os.environ.get("PREFER", "").lower():
        if o in opts:
            return o.upper()
    if "i" in opts:
        return "I"
    for o in opts:
        if o != "a":
            return o.upper()
    return None


def auto(disk, log_path):
    vice = subprocess.Popen([VICE, "-default", "+saveres", "-sounddev", "dummy", "-warp",
                      "-cartcrt", CRT, "-IDE64image1", os.path.abspath(disk),
                      "-remotemonitor", "-remotemonitoraddress", "ip4://127.0.0.1:%d" % PORT],
                     cwd=HERE, stdout=open(os.path.join(HERE, "vice.log"), "w"),
                     stderr=subprocess.STDOUT)
    time.sleep(4)
    m = monitor()
    m.cmd('l "%s" 0' % FSCK.replace("\\", "/"))
    m.cmd("g 080b")
    time.sleep(2)
    m.stop()
    for k in ("0", "N", "1", "RETURN"):
        press(m, k)
        m.cmd("x")
        time.sleep(0.6)
        m.stop()
    log = []
    answered = 0
    for _ in range(400):
        m.cmd("x")
        time.sleep(1.0)
        m.stop()
        lines = screen_text(m)
        body = [ln for ln in lines if ln.strip()]
        last = body[-1] if body else ""
        if any("turn off" in ln for ln in lines):
            log.append("\n".join(lines))
            break
        if last.rstrip().endswith("?"):
            key = answer_for(last)
            log.append("\n".join(lines))
            log.append(">>> answer %s" % key)
            if key is None:
                break
            press(m, key)
            answered += 1
    m.cmd("quit")
    try:  # a VICE left running keeps the monitor port: the next run would talk to it
        vice.wait(15)
    except subprocess.TimeoutExpired:
        vice.kill()
        vice.wait()
    with open(log_path, "w") as f:
        f.write("\n\n".join(log) + "\n")
    print(log[-1] if log else "(nothing)")
    print("answered", answered)


def monitor():
    m = Monitor(PORT)
    m.stop()
    return m


def press(m, key, frames=4):
    parts = key.split("+")
    held = [MATRIX[p] for p in parts[:-1]]
    r, c = MATRIX[parts[-1]]
    for hr, hc in held:  # modifiers: down, then the key, then up again
        m.cmd("keymatrix %d %d %d" % (hr, hc, frames + 4))
    m.cmd("keymatrix %d %d %d" % (r, c, frames))


def main():
    what = sys.argv[1]
    if what == "start":
        disk = os.path.abspath(sys.argv[2])
        subprocess.Popen([VICE, "-default", "+saveres", "-sounddev", "dummy", "-warp",
                          "-cartcrt", CRT, "-IDE64image1", disk,
                          "-remotemonitor", "-remotemonitoraddress", "ip4://127.0.0.1:%d" % PORT],
                         cwd=HERE, stdout=open(os.path.join(HERE, "vice.log"), "w"),
                         stderr=subprocess.STDOUT)
        time.sleep(4)
        m = monitor()
        print(m.cmd('l "%s" 0' % FSCK.replace("\\", "/")))
        m.cmd("g 080b")
    elif what == "shot":
        m = monitor()
        m.cmd('screenshot "%s" 2' % os.path.join(HERE, sys.argv[2]).replace("\\", "/"))
        m.cmd("x")
    elif what == "keys":
        m = monitor()
        for word in sys.argv[2:]:
            keys = [word] if word.upper() in MATRIX or "+" in word else list(word)
            for k in keys:
                press(m, k.upper())
                m.cmd("x")
                time.sleep(0.4)
                m.stop()
        m.cmd("x")
    elif what == "run":
        time.sleep(float(sys.argv[2]))
    elif what == "auto":
        auto(sys.argv[2], sys.argv[3])
    elif what == "quit":
        m = monitor()
        m.cmd("quit")


if __name__ == "__main__":
    main()
