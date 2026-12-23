#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""PC Drive window: share folders on this computer with Ultimates and IDE64s.

The same shares are served two ways at once, each with its own log:

    Ultimate (PC Drive)  the Ultimate connects to this PC, TCP port 6510; its
                         file browser shows the shares under /pc
    IDE64 (PCLink)       this PC connects to the PCLink port of the machine the
                         IDE64 is in, TCP port 64245, as ideservd -m vice does;
                         or to an IDE64 cartridge on this PC's USB; or answers
                         a C64 with an RR-Net/ETH64 on UDP port 64000 + N

The two need no common port: one listens on this PC, the other connects out.

    pcdrive_gui.py                  open the window
    pcdrive_gui.py --start          open it and start serving
    pcdrive_gui.py --settings FILE  keep the settings in FILE

Settings are kept in pcdrive.json in the user's settings folder (%APPDATA%\\PCDrive,
~/Library/Application Support/PCDrive or ~/.config/pcdrive). Needs Python 3.8 or
newer with tkinter, which Windows and macOS Python have; on Debian or Ubuntu
install it with `sudo apt install python3-tk`.
"""

import argparse
import json
import os
import queue
import socket
import sys
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk
except ImportError:  # pragma: no cover - depends on the system
    sys.exit("pcdrive_gui needs tkinter. On Debian or Ubuntu: sudo apt install python3-tk")

import pcdrive_server as srv  # noqa: E402
import pclink  # noqa: E402

APP_NAME = "PC Drive"
# The share list's Writable column, a tickbox and a word
WRITABLE_MARK = "\u2611 Yes"
READ_ONLY_MARK = "\u2610 No"
MAX_LOG_LINES = 5000   # the default; Options can change it
ALL_CARDS = "All network cards"
NAME_CHOICES = (
    ("dot", "GAME.PRG shows as GAME, a PRG; saving makes GAME.PRG"),
    ("comma", "GAME.PRG shows as GAME, a PRG; saving makes GAME,PRG"),
    ("whole", "GAME.PRG shows as GAME.PRG, a PRG; saving makes GAME"))
LOG_LEVELS = ((0, "Errors only"), (1, "Normal"), (2, "Every request"))
ERROR_WORDS = ("error", "cannot", "couldn't", "failed", "refused", "denied", "status ",
               "timeout", "frame too long")


def default_settings_path():
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "PCDrive", "pcdrive.json")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/PCDrive/pcdrive.json")
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "pcdrive", "pcdrive.json")


def default_settings():
    return {
        "shares": [],                    # [{"name": ..., "folder": ..., "writable": bool}]
        "ultimate": {"enabled": True, "port": srv.DEFAULT_PORT, "password": "",
                     "discovery": True, "name": socket.gethostname()},
        "ide64": {"enabled": False,
                  "network": True, "addresses": "",    # HOST[:PORT], commas between
                  "usb": False, "usb_devices": "",     # serial numbers; empty: the first one
                  "eth": False, "eth_networks": "0",   # N or N@ADDRESS, commas between
                  "images": False,
                  "image_writes": False},              # IDEDOS may change .hdd files
        "log_level": 1,                  # 0 errors only, 1 normal, 2 every request
        "options": {"bind": "",          # the address Ultimates connect to; "" for all
                    "follow_links": False,
                    "names": "dot",      # pclink.NAME_CONVERSIONS
                    "log_lines": MAX_LOG_LINES},
        "autostart": False,
        "geometry": "",
    }


def store_python_copy(path):
    """The settings a Microsoft Store Python saved for path, or None.

    A Store Python's writes to a new file in %APPDATA% go to its own package
    folder instead (Packages\\PythonSoftwareFoundation.Python.3.x_...\\LocalCache\\Roaming),
    where no other Python sees them: the window started with `python`
    (the Store one) and then with a double-click on pcdrive.pyw (a python.org
    one) kept two settings files. The newest such copy, for a path in
    %APPDATA%."""
    appdata, local = os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA")
    if os.name != "nt" or not appdata or not local:
        return None
    try:
        rel = os.path.relpath(os.path.abspath(path), os.path.abspath(appdata))
    except ValueError:  # another drive
        return None
    if rel.startswith(os.pardir):
        return None
    copies = []
    packages = os.path.join(local, "Packages")
    try:
        names = os.listdir(packages)
    except OSError:
        return None
    for name in names:
        if name.startswith("PythonSoftwareFoundation.Python."):
            copy = os.path.join(packages, name, "LocalCache", "Roaming", rel)
            if os.path.isfile(copy):
                copies.append((os.path.getmtime(copy), copy))
    return max(copies)[1] if copies else None


def load_settings(path):
    settings = default_settings()
    if not os.path.exists(path):
        # Saved by a Store Python, which this Python can't see in %APPDATA%: start
        # from that; the next save writes it to path
        path = store_python_copy(path) or path
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return settings
    if not isinstance(data, dict):
        return settings
    for key, value in data.items():
        if isinstance(settings.get(key), dict) and isinstance(value, dict):
            settings[key].update(value)
        elif key in settings:
            settings[key] = value
    # The first window had one "Allow writing" for all shares
    shares = settings["shares"] if isinstance(settings["shares"], list) else []
    settings["shares"] = [entry for entry in shares if isinstance(entry, dict)
                          and isinstance(entry.get("name"), str)
                          and isinstance(entry.get("folder"), str)]
    for entry in settings["shares"]:
        entry["writable"] = bool(entry.get("writable", data.get("writable", False)))
    if "log_level" not in data and data.get("detail"):  # the first window's switch
        settings["log_level"] = 2
    if settings["log_level"] not in (0, 1, 2):
        settings["log_level"] = 1
    if settings["options"].get("names") not in pclink.NAME_CONVERSIONS:
        settings["options"]["names"] = "dot"
    settings["options"]["log_lines"] = log_lines_of(settings["options"].get("log_lines"))
    ide = settings["ide64"]
    old = ide.pop("targets", None)  # the one field of the first window
    saved = data.get("ide64") if isinstance(data.get("ide64"), dict) else {}
    if isinstance(old, str) and not any(k in saved for k in ("network", "usb", "eth")):
        split_targets(ide, old)
    return settings


def log_lines_of(value, default=MAX_LOG_LINES):
    """A number of log lines to keep, 100..1000000; default when it isn't one."""
    try:
        n = int(str(value).strip())
    except ValueError:
        return default
    return max(100, min(n, 1000000))


def bind_address(text):
    """The listen address of the options: "" (or All network cards) is all; raises
    ValueError for something that isn't an IPv4 address."""
    text = (text or "").strip()
    if not text or text == ALL_CARDS or text == "0.0.0.0":
        return "0.0.0.0"
    try:
        socket.inet_aton(text)
        if text.count(".") != 3:
            raise OSError
    except OSError:
        raise ValueError("The listen address %s is not an address of this PC like "
                         "192.168.0.10 (Options)." % text)
    return text


def _is_usb(spec):
    return pclink.usb_target(spec)[0]


def _is_eth(spec):
    low = spec.strip().lower()
    return low == "eth" or low[:4] in ("eth:", "eth@")


def _items(text):
    return [part.strip() for part in text.replace(";", ",").split(",") if part.strip()]


def split_targets(ide, text):
    """The first window's one field ("host, usb, eth:1") into the three links."""
    addresses, devices, networks = [], [], []
    usb = False
    for part in _items(text):
        if _is_usb(part):
            usb = True
            device = pclink.usb_target(part)[1]
            if device:
                devices.append(device)
        elif _is_eth(part):
            rest = part[3:].lstrip(":")
            networks.append(rest if not rest.startswith("@") else "0" + rest)
            if not networks[-1]:
                networks[-1] = "0"
        else:
            addresses.append(part)
    ide.update({"network": bool(addresses) or not (usb or networks),
                "addresses": ", ".join(addresses),
                "usb": usb, "usb_devices": ", ".join(devices),
                "eth": bool(networks), "eth_networks": ", ".join(networks) or "0"})


def ide64_targets(ide):
    """The PCLink targets the ticked IDE64 links ask for, checked; raises ValueError."""
    if not (ide.get("network") or ide.get("usb") or ide.get("eth")):
        raise ValueError("Tick how the IDE64s are reached: network, USB cable or ethernet.")
    specs = []
    if ide.get("network"):
        addresses = _items(ide.get("addresses", ""))
        if not addresses:
            raise ValueError("Give the address of the machine the IDE64 is in (an Ultimate "
                             "or VICE), or untick Network.")
        for address in addresses:
            if _is_usb(address) or _is_eth(address):
                raise ValueError("%s is not a network address: tick USB cable or Ethernet "
                                 "for that link." % address)
        specs += addresses
    if ide.get("usb"):
        devices = _items(ide.get("usb_devices", ""))
        specs += [d if _is_usb(d) else "usb:" + d for d in devices] or ["usb"]
    if ide.get("eth"):
        networks = _items(ide.get("eth_networks", ""))
        specs += [n if _is_eth(n) else "eth" + n if n.startswith("@") else "eth:" + n
                  for n in networks] or ["eth"]
    return parse_targets(", ".join(specs))


def save_settings(path, settings):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def local_addresses():
    """This computer's IPv4 addresses on the LAN, the ones to type into an Ultimate."""
    found = []
    try:  # the address the default route leaves from; sends nothing
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))
        found.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for addr in socket.gethostbyname_ex(socket.gethostname())[2]:
            if addr not in found and not addr.startswith(("127.", "169.254.")):
                found.append(addr)
    except OSError:
        pass
    return found


def parse_targets(text):
    """'host, host:port, usb' -> the targets, checked; raises ValueError.

    A target is HOST[:PORT] for the TCP link to an Ultimate or VICE, or "usb" /
    "usb:SERIAL" for an IDE64 cartridge on this PC's USB.
    """
    targets = []
    seen = set()
    for part in text.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        name = pclink.target_name(part)  # raises ValueError for a bad one
        if name.lower() in seen:
            raise ValueError("%s is listed twice." % name)
        if name.startswith("ethernet network") and any(
                t.split(" on ")[0] == name.lower().split(" on ")[0] for t in seen):
            raise ValueError("Ethernet network %s is listed twice." % name.split()[2])
        if name == "USB" and any(t.startswith("usb") for t in seen) or \
                name.startswith("USB ") and "usb" in seen:
            raise ValueError("Give either \"usb\" or the serial numbers of the USB devices, "
                             "not both.")
        seen.add(name.lower())
        targets.append(part)
    return targets


def human_bytes(n):
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "bytes" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%d" % n


# --------------------------------------------------------------------------
# The services, run in this process
# --------------------------------------------------------------------------

class Link:
    """One PCLink connection to an IDE64 machine."""

    def __init__(self, shares, target, log, detail, images=False, follow_links=False,
                 names="dot", image_writes=False):
        self.stop = threading.Event()
        self.server = pclink.PCLinkServer(pclink.partitions_from_shares(shares, False),
                                          follow_links=follow_links,
                                          nameconversion=pclink.NAME_CONVERSIONS[names],
                                          log=log, verbose=detail, images=images,
                                          image_writes=image_writes)
        self.driver = pclink.make_driver(target, log=log, stop=self.stop)
        self.thread = threading.Thread(target=pclink.run_link,
                                       args=(self.server, self.driver, self.stop),
                                       daemon=True, name="pclink-%s" % self.driver.where())

    def where(self):
        return self.driver.where()

    def connected(self):
        return self.driver.inited

    def problem(self):
        """A few words on why the link can't connect yet (USB in use), or None."""
        short_why = getattr(self.driver, "short_why", None)
        return short_why() if short_why else None

    def close(self):
        self.stop.set()
        self.driver.interrupt()  # wakes a blocked read; the link thread closes the device


class Services:
    """The PC Drive listener and the PCLink links for one set of settings."""

    def __init__(self, settings, log_ultimate, log_ide64):
        self.settings = settings
        self.log_ultimate = log_ultimate
        self.log_ide64 = log_ide64
        self.server = None
        self.server_thread = None
        self.discovery_stop = threading.Event()
        self.links = []

    @staticmethod
    def shares_of(settings):
        shares = []
        names = set()
        for entry in settings["shares"]:
            name, folder = entry["name"].strip(), entry["folder"]
            if not name or any(c in name for c in "/\\:"):
                raise ValueError("The share name %r can't be used." % name)
            if name.lower() in names:
                raise ValueError("Two shares are called %r." % name)
            if not os.path.isdir(folder):
                raise ValueError("The folder of %r is not there:\n%s" % (name, folder))
            names.add(name.lower())
            shares.append(srv.Share(name, folder, bool(entry.get("writable"))))
        if not shares:
            raise ValueError("Add a folder to share first.")
        return shares

    def start(self):
        """Starts what the settings enable; raises ValueError or OSError."""
        s = self.settings
        shares = self.shares_of(s)
        if not s["ultimate"]["enabled"] and not s["ide64"]["enabled"]:
            raise ValueError("Turn on serving Ultimates, IDE64s or both.")
        targets = ide64_targets(s["ide64"]) if s["ide64"]["enabled"] else []
        detail = s["log_level"] >= 2
        o = s["options"]
        bind = bind_address(o["bind"])
        if s["ultimate"]["enabled"]:
            u = s["ultimate"]
            config = types.SimpleNamespace(
                shares=shares, writable=False, port=int(u["port"]), bind=bind,
                password=u["password"], name=u["name"] or socket.gethostname(),
                follow_links=bool(o["follow_links"]), no_discovery=not u["discovery"],
                verbose=2 if detail else 1)
            self.server = srv.Server(config, log=self.log_ultimate)  # OSError: port in use
            self.server_thread = threading.Thread(target=self.server.serve_forever,
                                                  kwargs={"poll_interval": 0.3},
                                                  daemon=True, name="pcdrive")
            self.server_thread.start()
            self.log_ultimate(1, "serving on port %d%s%s" % (
                config.port, "" if bind == "0.0.0.0" else " of " + bind,
                ", password set" if config.password else ""))
            for share in shares:
                self.log_ultimate(1, "share %-10s %s (%s)" % (
                    share.name, share.root, "writable" if share.writable else "read-only"))
            if u["discovery"]:
                self.discovery_stop.clear()
                threading.Thread(target=srv.discovery_responder,
                                 args=(config, self.log_ultimate, self.discovery_stop),
                                 daemon=True, name="pcdrive-discovery").start()
        for target in targets:
            link = Link(shares, target, self.log_ide64, detail,
                        images=bool(s["ide64"].get("images")),
                        follow_links=bool(o["follow_links"]), names=o["names"],
                        image_writes=bool(s["ide64"].get("images"))
                        and bool(s["ide64"].get("image_writes")))
            self.links.append(link)
            self.log_ide64(1, "PCLink to %s" % link.where())
            if not s["ultimate"]["enabled"]:
                for n, share in enumerate(shares[:pclink.PARTITION_NUM], start=1):
                    self.log_ide64(1, "partition %d %-10s %s (%s)" % (
                        n, share.name, share.root, "writable" if share.writable else "read-only"))
            link.thread.start()

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server.close_clients()
            self.server_thread.join(2)
            self.log_ultimate(1, "stopped")
            self.server = None
        self.discovery_stop.set()
        for link in self.links:
            link.close()
        for link in self.links:
            link.thread.join(2)
        if self.links:
            self.log_ide64(1, "stopped")
        self.links = []

    def set_detail(self, on):
        if self.server:
            self.server.verbose = 2 if on else 1
        for link in self.links:
            link.server.verbose = on


# --------------------------------------------------------------------------
# The window
# --------------------------------------------------------------------------

class LogView(ttk.Frame):
    """A read-only log that follows new lines unless the user has scrolled up."""

    def __init__(self, master):
        super().__init__(master)
        self.text = tk.Text(self, wrap="none", height=14, state="disabled", undo=False,
                            font=("Consolas", 9) if os.name == "nt" else ("Courier", 10))
        ys = ttk.Scrollbar(self, orient="vertical", command=self.text.yview)
        xs = ttk.Scrollbar(self, orient="horizontal", command=self.text.xview)
        self.text.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.text.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.text.tag_configure("error", foreground="#b00020")
        self.text.tag_configure("time", foreground="#707070")
        self.text.tag_configure("source", foreground="#2060a0")
        self.lines = 0
        self.max_lines = MAX_LOG_LINES

    def add(self, stamp, source, text, error):
        follow = self.text.yview()[1] >= 0.999
        self.text.configure(state="normal")
        self.text.insert("end", stamp + " ", ("time",))
        if source:
            self.text.insert("end", source + " ", ("source",))
        self.text.insert("end", text + "\n", ("error",) if error else ())
        self.lines += 1
        self.trim()
        self.text.configure(state="disabled")
        if follow:
            self.text.see("end")

    def set_max_lines(self, n):
        self.max_lines = n
        self.text.configure(state="normal")
        self.trim()
        self.text.configure(state="disabled")

    def trim(self):
        if self.lines > self.max_lines:
            drop = self.lines - self.max_lines
            self.text.delete("1.0", "%d.0" % (drop + 1))
            self.lines -= drop

    def clear(self):
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")
        self.lines = 0

    def content(self):
        return self.text.get("1.0", "end-1c")


class App:
    def __init__(self, root, settings_path, start=False):
        self.root = root
        self.settings_path = settings_path
        self.settings = load_settings(settings_path)
        self.services = None
        self.queue = queue.Queue()
        self.controls = []   # widgets locked while serving
        self.needs = []      # (widget, tickboxes that must be on for it to be changed)
        self.option_controls = []  # the Options window's widgets locked while serving
        self.options_window = None
        self.jobs = {}       # the timers, cancelled when the window closes

        root.title(APP_NAME)
        root.minsize(720, 560)
        if self.settings.get("geometry"):
            try:
                root.geometry(self.settings["geometry"])
            except tk.TclError:
                pass
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.build()
        self.load_into_widgets()
        self.sync_widgets()
        self.jobs["pump"] = root.after(100, self.pump)
        self.jobs["status"] = root.after(1000, self.refresh_status)
        if start or self.settings.get("autostart"):
            self.jobs["start"] = root.after(300, self.start)

    # --- layout ---------------------------------------------------------------

    def build(self):
        root = self.root
        outer = ttk.Frame(root, padding=8)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.columnconfigure(1, weight=1)
        outer.rowconfigure(3, weight=1)

        # Shared folders
        shares = ttk.LabelFrame(outer, text="Shared folders", padding=6)
        shares.grid(row=0, column=0, columnspan=2, sticky="nsew")
        shares.columnconfigure(0, weight=1)
        self.share_list = ttk.Treeview(shares, columns=("name", "writable", "folder"),
                                       show="headings", height=4, selectmode="browse")
        self.share_list.heading("name", text="Name")
        self.share_list.heading("writable", text="Writable")
        self.share_list.heading("folder", text="Folder on this computer")
        self.share_list.column("name", width=140, stretch=False)
        self.share_list.column("writable", width=80, stretch=False, anchor="center")
        self.share_list.column("folder", width=420)
        self.share_list.grid(row=0, column=0, rowspan=3, sticky="nsew")
        self.share_list.bind("<Button-1>", self.share_clicked)
        self.share_list.bind("<Double-1>", self.share_double_clicked)
        buttons = ttk.Frame(shares)
        buttons.grid(row=0, column=1, sticky="n", padx=(6, 0))
        for label, command in (("Add folder…", self.add_share), ("Rename…", self.rename_share),
                               ("Remove", self.remove_share)):
            b = ttk.Button(buttons, text=label, command=command, width=12)
            b.pack(fill="x", pady=1)
            self.controls.append(b)
        # Works while serving too, so it isn't one of the controls
        self.writable_button = ttk.Button(buttons, text="Allow writing",
                                          command=self.writable_pressed, width=14)
        self.writable_button.pack(fill="x", pady=(6, 1))
        self.share_list.bind("<<TreeviewSelect>>", self.sync_writable_button)
        ttk.Label(shares, foreground="#505050",
                  text="Writable: tick it to let the machines save, rename and delete files in "
                       "that folder. Double-click a name to rename.").grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))

        # Ultimate
        ult = ttk.LabelFrame(outer, text="Ultimate (PC Drive)", padding=6)
        ult.grid(row=1, column=0, sticky="nsew", pady=(8, 0), padx=(0, 4))
        ult.columnconfigure(1, weight=1)
        self.ult_enabled = tk.BooleanVar()
        cb = ttk.Checkbutton(ult, text="Serve Ultimates", variable=self.ult_enabled,
                             command=self.option_changed)
        cb.grid(row=0, column=0, columnspan=2, sticky="w")
        self.controls.append(cb)
        self.ult_port = tk.StringVar()
        self.ult_password = tk.StringVar()
        self.ult_name = tk.StringVar()
        for row, (label, var, show) in enumerate((("Port", self.ult_port, None),
                                                  ("Password", self.ult_password, "•"),
                                                  ("Name", self.ult_name, None)), start=1):
            ttk.Label(ult, text=label).grid(row=row, column=0, sticky="w")
            e = ttk.Entry(ult, textvariable=var, show=show or "")
            e.grid(row=row, column=1, sticky="ew", pady=1)
            e.bind("<FocusOut>", self.field_left)
            self.controls.append(e)
            self.needs.append((e, [self.ult_enabled]))
        self.ult_discovery = tk.BooleanVar()
        cb = ttk.Checkbutton(ult, text="Let Ultimates find this PC", variable=self.ult_discovery,
                             command=self.option_changed)
        cb.grid(row=4, column=0, columnspan=2, sticky="w")
        self.controls.append(cb)
        self.needs.append((cb, [self.ult_enabled]))
        # The first is the one the default route leaves from: on a PC with VPN,
        # Hyper-V or WSL adapters the others are seldom what the Ultimate can reach.
        addrs = local_addresses()
        text = "This PC: %s" % (addrs[0] if addrs else "address unknown")
        if len(addrs) > 1:
            text += " (also %s)" % ", ".join(addrs[1:3]) + (", ..." if len(addrs) > 3 else "")
        ttk.Label(ult, text=text, foreground="#505050", wraplength=320).grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.ult_status = ttk.Label(ult, text="Stopped", wraplength=320, justify="left")
        self.ult_status.grid(row=6, column=0, columnspan=2, sticky="w", pady=(4, 0))

        # IDE64
        ide = ttk.LabelFrame(outer, text="IDE64 (PCLink)", padding=6)
        ide.grid(row=1, column=1, sticky="nsew", pady=(8, 0), padx=(4, 0))
        ide.columnconfigure(1, weight=1)
        self.ide_enabled = tk.BooleanVar()
        cb = ttk.Checkbutton(ide, text="Serve IDE64s", variable=self.ide_enabled,
                             command=self.option_changed)
        cb.grid(row=0, column=0, columnspan=2, sticky="w")
        self.controls.append(cb)
        # One tickbox and one field per way to reach an IDE64; any of them can be on
        self.ide_network, self.ide_addresses = tk.BooleanVar(), tk.StringVar()
        self.ide_usb, self.ide_usb_devices = tk.BooleanVar(), tk.StringVar()
        self.ide_eth, self.ide_eth_networks = tk.BooleanVar(), tk.StringVar()
        self.ide_link_boxes = {}
        self.ide_link_fields = {}
        for n, (key, on, text, label, value, hint) in enumerate((
                ("network", self.ide_network, "Network: an IDE64 core in an Ultimate, or VICE",
                 "Addresses", self.ide_addresses,
                 "address, or address:port; commas between"),
                ("usb", self.ide_usb, "USB cable from an IDE64 cartridge to this PC",
                 "Serial numbers", self.ide_usb_devices,
                 "empty: the first IDE64 found"),
                ("eth", self.ide_eth, "Ethernet: a C64 with an RR-Net or ETH64",
                 "Networks", self.ide_eth_networks,
                 "0 unless changed in IDEDOS"))):
            row = 1 + 3 * n
            cb = ttk.Checkbutton(ide, text=text, variable=on, command=self.option_changed)
            cb.grid(row=row, column=0, columnspan=2, sticky="w", pady=(4, 0))
            self.controls.append(cb)
            self.needs.append((cb, [self.ide_enabled]))
            ttk.Label(ide, text=label).grid(row=row + 1, column=0, sticky="w", padx=(22, 6))
            e = ttk.Entry(ide, textvariable=value)
            e.grid(row=row + 1, column=1, sticky="ew", pady=1)
            e.bind("<FocusOut>", self.field_left)
            self.controls.append(e)
            self.needs.append((e, [self.ide_enabled, on]))
            ttk.Label(ide, text=hint, foreground="#505050").grid(
                row=row + 2, column=1, sticky="w")
            self.ide_link_boxes[key] = cb
            self.ide_link_fields[key] = e
        self.ide_images = tk.BooleanVar()
        cb = ttk.Checkbutton(ide, variable=self.ide_images, command=self.option_changed,
                             text="Open .d64/.d71/.d81 and IDE64 .hdd files as folders")
        cb.grid(row=10, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.controls.append(cb)
        self.needs.append((cb, [self.ide_enabled]))
        self.ide_images_box = cb
        self.ide_image_writes = tk.BooleanVar()
        cb = ttk.Checkbutton(ide, variable=self.ide_image_writes, command=self.option_changed,
                             text="Let IDEDOS save into .hdd files (in writable shares)")
        cb.grid(row=11, column=0, columnspan=2, sticky="w", padx=(22, 0))
        self.controls.append(cb)
        self.needs.append((cb, [self.ide_enabled, self.ide_images]))
        self.ide_image_writes_box = cb
        self.ide_status = ttk.Label(ide, text="Stopped", wraplength=320, justify="left")
        self.ide_status.grid(row=12, column=0, columnspan=2, sticky="w", pady=(4, 0))

        # Start / stop
        bar = ttk.Frame(outer)
        bar.grid(row=2, column=0, columnspan=2, sticky="ew", pady=8)
        self.start_button = ttk.Button(bar, text="Start", command=self.toggle, width=12)
        self.start_button.pack(side="left")
        self.autostart = tk.BooleanVar()
        ttk.Checkbutton(bar, text="Start when this program opens", variable=self.autostart,
                        command=self.save).pack(side="left", padx=12)
        # The Options page's log level too: the tickbox is level 2, off is level 1
        self.log_level = tk.IntVar(value=1)
        ttk.Checkbutton(bar, text="Log every request", variable=self.log_level,
                        onvalue=2, offvalue=1, command=self.level_changed).pack(side="left")
        ttk.Button(bar, text="Save log…", command=self.save_log).pack(side="right")
        ttk.Button(bar, text="Clear log", command=self.clear_log).pack(side="right", padx=4)
        ttk.Button(bar, text="Options…", command=self.open_options).pack(side="right",
                                                                         padx=(0, 8))
        self.opt_bind = tk.StringVar()
        self.opt_follow = tk.BooleanVar()
        self.opt_names = tk.StringVar()
        self.opt_lines = tk.StringVar()

        # Logs
        self.tabs = ttk.Notebook(outer)
        self.tabs.grid(row=3, column=0, columnspan=2, sticky="nsew")
        self.log_ult = LogView(self.tabs)
        self.log_ide = LogView(self.tabs)
        self.log_all = LogView(self.tabs)
        self.tabs.add(self.log_ult, text="Ultimate log")
        self.tabs.add(self.log_ide, text="IDE64 log")
        self.tabs.add(self.log_all, text="All")

    # --- settings <-> widgets ---------------------------------------------------

    def load_into_widgets(self):
        s = self.settings
        for item in self.share_list.get_children():
            self.share_list.delete(item)
        for entry in s["shares"]:
            self.share_list.insert("", "end", values=(
                entry["name"], WRITABLE_MARK if entry.get("writable") else READ_ONLY_MARK,
                entry["folder"]))
        self.share_list.selection_set(self.share_list.get_children()[:1])
        self.sync_writable_button()
        u = s["ultimate"]
        self.ult_enabled.set(bool(u["enabled"]))
        self.ult_port.set(str(u["port"]))
        self.ult_password.set(u["password"])
        self.ult_name.set(u["name"])
        self.ult_discovery.set(bool(u["discovery"]))
        ide = s["ide64"]
        self.ide_enabled.set(bool(ide["enabled"]))
        self.ide_network.set(bool(ide["network"]))
        self.ide_addresses.set(ide["addresses"])
        self.ide_usb.set(bool(ide["usb"]))
        self.ide_usb_devices.set(ide["usb_devices"])
        self.ide_eth.set(bool(ide["eth"]))
        self.ide_eth_networks.set(ide["eth_networks"])
        self.ide_images.set(bool(ide["images"]))
        self.ide_image_writes.set(bool(ide.get("image_writes")))
        self.log_level.set(int(s["log_level"]))
        o = s["options"]
        self.opt_bind.set(o["bind"] or ALL_CARDS)
        self.opt_follow.set(bool(o["follow_links"]))
        self.opt_names.set(o["names"])
        self.opt_lines.set(str(o["log_lines"]))
        for view in (self.log_ult, self.log_ide, self.log_all):
            view.set_max_lines(o["log_lines"])
        self.autostart.set(bool(s["autostart"]))

    def read_widgets(self, strict=True):
        """Settings from the widgets; raises ValueError for a bad port (strict), else
        keeps the port saved before."""
        s = self.settings
        s["shares"] = [self.share_of(i) for i in self.share_list.get_children()]
        try:
            port = int(self.ult_port.get())
        except ValueError:
            port = 0
        if not 0 < port < 65536:
            if strict:
                raise ValueError("The port must be a number from 1 to 65535.")
            port = s["ultimate"]["port"]
        s["ultimate"] = {"enabled": self.ult_enabled.get(), "port": port,
                         "password": self.ult_password.get(),
                         "discovery": self.ult_discovery.get(),
                         "name": self.ult_name.get().strip()}
        s["ide64"] = {"enabled": self.ide_enabled.get(),
                      "network": self.ide_network.get(),
                      "addresses": self.ide_addresses.get().strip(),
                      "usb": self.ide_usb.get(),
                      "usb_devices": self.ide_usb_devices.get().strip(),
                      "eth": self.ide_eth.get(),
                      "eth_networks": self.ide_eth_networks.get().strip(),
                      "images": self.ide_images.get(),
                      "image_writes": self.ide_image_writes.get()}
        s["log_level"] = self.log_level.get()
        bind = self.opt_bind.get().strip()
        s["options"] = {"bind": "" if bind in (ALL_CARDS, "0.0.0.0") else bind,
                        "follow_links": self.opt_follow.get(),
                        "names": self.opt_names.get() if self.opt_names.get()
                        in pclink.NAME_CONVERSIONS else "dot",
                        "log_lines": log_lines_of(self.opt_lines.get(),
                                                  s["options"]["log_lines"])}
        s["autostart"] = self.autostart.get()
        return s

    def save(self):
        self.read_widgets(strict=False)
        self.settings["geometry"] = self.root.geometry()
        try:
            save_settings(self.settings_path, self.settings)
        except OSError as exc:
            self.log("", 1, "couldn't save the settings: %s" % exc)

    def field_left(self, event=None):
        """The cursor left a field: keep what was typed."""
        try:
            self.save()
        except tk.TclError:  # the window is closing
            pass

    def option_changed(self):
        """A tickbox changed: grey out what it turns off, and keep the setting."""
        self.sync_widgets()
        self.save()

    def sync_widgets(self):
        """Everything is locked while serving; when stopped, a field is greyed out
        while a tickbox it belongs to is off."""
        running = bool(self.services)
        for w in self.controls + self.option_controls:
            w.state(["disabled"] if running else ["!disabled"])
        if not running:
            for w, needs in self.needs:
                if not all(v.get() for v in needs):
                    w.state(["disabled"])

    # --- shares -------------------------------------------------------------------

    def share_of(self, item):
        """The settings entry of one row of the share list."""
        name, mark, folder = self.share_list.item(item, "values")
        return {"name": str(name), "folder": str(folder), "writable": str(mark) == WRITABLE_MARK}

    def share_clicked(self, event):
        if self.share_list.identify_region(event.x, event.y) != "cell" or \
                self.share_list.identify_column(event.x) != "#2":
            return None
        item = self.share_list.identify_row(event.y)
        if item:
            self.share_list.selection_set(item)
            self.toggle_writable(item)
        return "break"

    def share_double_clicked(self, event):
        if self.share_list.identify_column(event.x) == "#2":
            return "break"  # the second click of a fast double toggle
        self.rename_share()
        return "break"

    def toggle_writable(self, item):
        """Turns writing in one share on or off. While serving, it restarts: a machine
        asks what it may write only when it connects."""
        entry = self.share_of(item)
        self.share_list.item(item, values=(entry["name"],
                                           READ_ONLY_MARK if entry["writable"] else WRITABLE_MARK,
                                           entry["folder"]))
        self.save()
        self.sync_writable_button()
        if self.services:
            self.log("", 1, "%s is %s now, connecting again" % (
                entry["name"], "read-only" if entry["writable"] else "writable"))
            self.stop()
            self.start()

    def writable_item(self):
        """The row the button is for: the selected one."""
        sel = self.share_list.selection()
        return sel[0] if sel else None

    def writable_pressed(self):
        item = self.writable_item()
        if item:
            self.toggle_writable(item)

    def sync_writable_button(self, event=None):
        item = self.writable_item()
        writable = bool(item) and self.share_of(item)["writable"]
        self.writable_button.configure(text="Make read-only" if writable else "Allow writing")
        self.writable_button.state(["!disabled"] if item else ["disabled"])

    def add_share(self):
        folder = filedialog.askdirectory(parent=self.root, title="Folder to share",
                                         mustexist=True)
        if not folder:
            return
        folder = os.path.normpath(folder)
        taken = {str(self.share_list.item(i, "values")[0]).lower()
                 for i in self.share_list.get_children()}
        base = "".join(c for c in os.path.basename(folder) if c not in "/\\:") or "share"
        name, n = base, 2
        while name.lower() in taken:
            name, n = "%s%d" % (base, n), n + 1
        item = self.share_list.insert("", "end", values=(name, READ_ONLY_MARK, folder))
        self.share_list.selection_set(item)
        self.save()
        self.sync_writable_button()

    def rename_share(self):
        sel = self.share_list.selection()
        if not sel or self.services:
            return
        name, mark, folder = self.share_list.item(sel[0], "values")
        new = simpledialog.askstring(APP_NAME, "Name the machines see for\n%s" % folder,
                                     initialvalue=name, parent=self.root)
        if new is None:
            return
        new = new.strip()
        taken = {str(self.share_list.item(i, "values")[0]).lower()
                 for i in self.share_list.get_children() if i != sel[0]}
        if not new or any(c in new for c in "/\\:") or new.lower() in taken:
            messagebox.showerror(APP_NAME, "That name can't be used: it is empty, has / \\ or :, "
                                           "or another share has it.", parent=self.root)
            return
        self.share_list.item(sel[0], values=(new, mark, folder))
        self.save()

    def remove_share(self):
        if self.services:
            return
        for item in self.share_list.selection():
            self.share_list.delete(item)
        self.share_list.selection_set(self.share_list.get_children()[:1])
        self.save()
        self.sync_writable_button()

    # --- running ------------------------------------------------------------------

    def toggle(self):
        if self.services:
            self.stop()
        else:
            self.start()

    def start(self):
        if self.services:
            return
        services = None
        try:
            settings = self.read_widgets()
            # The worker threads get only the queue, never the window: a thread that
            # dropped the last reference to a Tk object would free it outside the
            # Tk thread, which Tcl aborts on.
            q = self.queue
            services = Services(json.loads(json.dumps(settings)),
                                lambda level, text: q.put(("ultimate", level, text)),
                                lambda level, text: q.put(("ide64", level, text)))
            services.start()
        except (ValueError, OSError) as exc:
            if isinstance(exc, OSError):
                bind = self.settings["options"]["bind"]
                text = "Can't listen on %sport %s: %s" % (
                    "address %s, " % bind if bind else "", self.ult_port.get(),
                    exc.strerror or exc)
            else:
                text = str(exc)
            if services:
                services.stop()  # what started before the failure
            self.log("", 1, text)
            messagebox.showerror(APP_NAME, text, parent=self.root)
            return
        self.services = services
        self.save()
        self.start_button.configure(text="Stop")
        self.sync_widgets()
        self.refresh_status(reschedule=False)

    def stop(self):
        if not self.services:
            return
        services, self.services = self.services, None
        services.stop()
        self.start_button.configure(text="Start")
        self.sync_widgets()
        self.refresh_status(reschedule=False)

    def level_changed(self):
        """The log level changed, in the bar or in Options: works at once."""
        if self.services:
            self.services.set_detail(self.log_level.get() >= 2)
        self.save()

    def lines_changed(self, event=None):
        n = log_lines_of(self.opt_lines.get(), self.settings["options"]["log_lines"])
        self.opt_lines.set(str(n))
        for view in (self.log_ult, self.log_ide, self.log_all):
            view.set_max_lines(n)
        self.save()

    def open_options(self):
        if self.options_window is not None and self.options_window.winfo_exists():
            self.options_window.lift()
            self.options_window.focus_set()
            return
        self.options_window = OptionsWindow(self)

    def on_close(self):
        self.close()
        self.root.destroy()

    def close(self):
        """Stops serving, keeps the settings and cancels the timers."""
        self.stop()
        self.save()
        if self.options_window is not None:
            self.options_window.close()
        for job in self.jobs.values():
            try:
                self.root.after_cancel(job)
            except tk.TclError:
                pass
        self.jobs.clear()

    # --- log and status -------------------------------------------------------------

    def log(self, source, level, text):
        self.queue.put((source, level, text))

    def pump(self, reschedule=True):
        """Moves queued log lines into the windows (tkinter wants it on its own thread)."""
        try:
            for _ in range(500):
                source, level, text = self.queue.get_nowait()
                stamp = time.strftime("%H:%M:%S")
                low = text.lower()
                error = any(w in low for w in ERROR_WORDS)
                if source and not error and self.log_level.get() == 0:
                    continue  # errors only: the lines that show in red
                if source == "ultimate":
                    self.log_ult.add(stamp, "", text, error)
                    self.log_all.add(stamp, "Ultimate", text, error)
                elif source == "ide64":
                    self.log_ide.add(stamp, "", text.replace("PCLink: ", "", 1), error)
                    self.log_all.add(stamp, "IDE64   ", text.replace("PCLink: ", "", 1), error)
                else:
                    self.log_all.add(stamp, "", text, error)
                    self.log_ult.add(stamp, "", text, error)
        except queue.Empty:
            pass
        if reschedule and "pump" in self.jobs:
            self.jobs["pump"] = self.root.after(100, self.pump)

    def refresh_status(self, reschedule=True):
        services = self.services
        if not services:
            self.ult_status.configure(text="Stopped")
            self.ide_status.configure(text="Stopped")
        else:
            if services.server:
                clients = services.server.client_list()
                port = services.server.config.port
                if not clients:
                    text = "Listening on port %d. No Ultimate connected." % port
                else:
                    lines = ["Listening on port %d. Connected:" % port]
                    for peer, since, requests, nbytes in clients:
                        lines.append("  %s since %s, %d requests, %s" % (
                            peer.rsplit(":", 1)[0], time.strftime("%H:%M", time.localtime(since)),
                            requests, human_bytes(nbytes)))
                    text = "\n".join(lines)
            else:
                text = "Off"
            self.ult_status.configure(text=text)
            if services.links:
                self.ide_status.configure(text="\n".join(
                    "%s: %s" % (link.where(), "connected" if link.connected() else (
                        "waiting for the device" + (": " + link.problem() if link.problem() else "")
                        if link.where().startswith("USB")
                        else "listening" if link.where().startswith("ethernet")
                        else "waiting"))
                    for link in services.links))
            else:
                self.ide_status.configure(text="Off")
        if reschedule and "status" in self.jobs:
            self.jobs["status"] = self.root.after(1000, self.refresh_status)

    def clear_log(self):
        for view in (self.log_ult, self.log_ide, self.log_all):
            view.clear()

    def save_log(self):
        path = filedialog.asksaveasfilename(parent=self.root, title="Save the log",
                                            defaultextension=".txt",
                                            initialfile=time.strftime("pcdrive-%Y%m%d-%H%M.txt"),
                                            filetypes=(("Text", "*.txt"), ("All files", "*")))
        if path:
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.log_all.content())


class OptionsWindow(tk.Toplevel):
    """The settings changed seldom. Each is saved when changed; the log ones work at
    once, the others are locked while serving like the main window."""

    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        self.title("%s options" % APP_NAME)
        self.transient(app.root)
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.close)
        grey = "#505050"
        body = ttk.Frame(self, padding=10)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        locked = []

        net = ttk.LabelFrame(body, text="Network", padding=6)
        net.grid(row=0, column=0, sticky="ew")
        net.columnconfigure(1, weight=1)
        ttk.Label(net, text="Listen on").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.bind_box = ttk.Combobox(net, textvariable=app.opt_bind, width=28,
                                     values=[ALL_CARDS] + local_addresses())
        self.bind_box.grid(row=0, column=1, sticky="ew")
        self.bind_box.bind("<<ComboboxSelected>>", lambda e: app.save())
        self.bind_box.bind("<FocusOut>", app.field_left)
        locked.append(self.bind_box)
        ttk.Label(net, foreground=grey, wraplength=400, justify="left",
                  text="The address of this PC that Ultimates connect to and find it on. "
                       "All network cards unless this PC is on several networks.").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(2, 0))

        files = ttk.LabelFrame(body, text="Shared folders", padding=6)
        files.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self.follow_box = ttk.Checkbutton(
            files, variable=app.opt_follow, command=app.option_changed,
            text="Follow links that lead outside the shared folders")
        self.follow_box.grid(row=0, column=0, sticky="w")
        locked.append(self.follow_box)
        ttk.Label(files, foreground=grey, wraplength=400, justify="left",
                  text="Off: a link or junction in a shared folder doesn't open the rest "
                       "of this PC's disk.").grid(row=1, column=0, sticky="w", pady=(2, 0))

        names = ttk.LabelFrame(body, text="IDE64 file names", padding=6)
        names.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        self.name_buttons = {}
        for row, (value, text) in enumerate(NAME_CHOICES):
            rb = ttk.Radiobutton(names, text=text, value=value, variable=app.opt_names,
                                 command=app.option_changed)
            rb.grid(row=row, column=0, sticky="w")
            locked.append(rb)
            self.name_buttons[value] = rb
        ttk.Label(names, foreground=grey, wraplength=400, justify="left",
                  text="How PC files show to IDEDOS, and what a file saved from the C64 "
                       "is called on the PC. The first is what ideservd does.").grid(
            row=len(NAME_CHOICES), column=0, sticky="w", pady=(2, 0))

        log = ttk.LabelFrame(body, text="Log", padding=6)
        log.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        self.level_buttons = {}
        for col, (value, text) in enumerate(LOG_LEVELS):
            rb = ttk.Radiobutton(log, text=text, value=value, variable=app.log_level,
                                 command=app.level_changed)
            rb.grid(row=0, column=col, sticky="w", padx=(0, 12))
            self.level_buttons[value] = rb
        lines = ttk.Frame(log)
        lines.grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Label(lines, text="Lines kept").pack(side="left", padx=(0, 6))
        self.lines_box = ttk.Spinbox(lines, textvariable=app.opt_lines, from_=500, to=100000,
                                     increment=500, width=8, command=app.lines_changed)
        self.lines_box.pack(side="left")
        self.lines_box.bind("<FocusOut>", app.lines_changed)
        self.lines_box.bind("<Return>", app.lines_changed)

        ttk.Label(body, foreground=grey, wraplength=400, justify="left",
                  text="Network, folder and file name options can't be changed while "
                       "serving: Stop first. The log options work at once.").grid(
            row=4, column=0, sticky="w", pady=(8, 0))
        ttk.Button(body, text="Close", command=self.close).grid(row=5, column=0, sticky="e",
                                                               pady=(8, 0))
        app.option_controls = locked
        app.sync_widgets()

    def close(self):
        app = self.app
        app.lines_changed()
        app.save()
        app.option_controls = []
        app.options_window = None
        try:
            self.destroy()
        except tk.TclError:
            pass


def main(argv=None):
    ap = argparse.ArgumentParser(description="PC Drive window: share folders with Ultimates "
                                             "and IDE64s, and watch what they do.")
    ap.add_argument("--settings", default=default_settings_path(),
                    help="settings file (default %(default)s)")
    ap.add_argument("--start", action="store_true", help="start serving at once")
    args = ap.parse_args(argv)
    root = tk.Tk()
    App(root, args.settings, start=args.start)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
