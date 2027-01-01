# SPDX-License-Identifier: GPL-2.0-or-later
"""IDE64 file manager plugins: read plugin releases, configs, and build MAN,USR.

The config of a plugin is the text format of Soci/Singular's manusr-gen (the
PLUGINS/REGISTRY files on an IDE64 disk). The MAN,USR format, the matching rules
and the size limit are explained in ide64-plugins.md.
"""

import html
import io
import json
import os
import re
import time
import urllib.parse
import urllib.request
import zipfile

VERSION = "1.2"  # the version of the IDE64 plugin tool this came from

MAX_MAN_USR = 1043  # safe on IDEDOS 0.90 (1043) and 0.91 (1045)
DEFAULT_PATH = b"1//PLUGINS/:"
KEYS = ("RETURN", "2", "3", "4")
DOWNLOAD_PAGE = "https://singularcrew.hu/ide64warez/appz"
DATES_PAGE = "https://singularcrew.hu/ide64warez/site/Tools/Plugins/"  # the files, with dates
MAX_DOWNLOAD = 16 * 1024 * 1024
MAX_FILE = 4 * 1024 * 1024  # largest file taken out of a release

PROGRAM, DRIVER = 0x1000, 0xD000  # load addresses of the two kinds of plugin

# Releases whose plugin file isn't named as the plugin is called
RENAME = {"a-play03": "ani"}
# Another priority than the release's own registry file has. SIDPLAY takes every PRG
# file on key 2, so at its own PRIO 2 it hides T64, TAR, Z64 and ZIP, which sort after it
PRIORITY = {"sidplay": 1}
# Releases left unticked at first, and why
NOT_BY_DEFAULT = {"mp3": "needs the MP3@64 card"}
NOTES = {"mp3": "Needs the MP3@64 card.",
         "asm": "Starts 1//UTILS/:TASS60K* or TASM*, which must be on the disk too."}


class ConfigError(ValueError):
    pass


# --- text <-> PETSCII ------------------------------------------------------

def to_petscii(text):
    """Letters in either case are the normal (unshifted) C64 letters; {hh} is any
    byte; _ is what an underscore in a PC file name becomes on the C64 ($A4)."""
    out = bytearray()
    i = 0
    while i < len(text):
        c = text[i]
        if c == "{":
            hit = re.compile(r"\{([0-9a-fA-F]{2})\}").match(text, i)
            if not hit:
                raise ConfigError("{ must start a code like {c1}")
            value = int(hit.group(1), 16)
            if value == 0:
                raise ConfigError("{00} can't be used: it ends the name")
            out.append(value)
            i = hit.end()
            continue
        if c == "_":
            out.append(0xA4)
        elif " " <= c <= "~":
            out.append(ord(c.upper()))
        else:
            raise ConfigError("%r is not a C64 character, use a code like {c1}" % c)
        i += 1
    return bytes(out)


def from_petscii(data):
    return "".join("_" if b == 0xA4 else
                   chr(b) if 0x20 <= b <= 0x7E and b != 0x7B and b != 0x5F and not 0x61 <= b <= 0x7A
                   else "{%02x}" % b for b in data)


# --- config text -----------------------------------------------------------

class Entry:
    """One line pair of MAN,USR: the key and pattern that start a plugin file."""

    def __init__(self, key, prio, file, pattern, line):
        self.key, self.prio, self.file, self.pattern, self.line = key, prio, file, pattern, line


def parse_config(text):
    """The entries of a config and its problems: ([Entry], [(line, message)])."""
    entries, problems = [], []
    file, key, prio = None, None, 2
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith(";"):
            continue
        word, _, rest = line.partition(" ")
        word, rest = word.upper(), rest.strip()
        try:
            if word == "KEY":
                if rest.upper() not in KEYS:
                    raise ConfigError("KEY must be RETURN, 2, 3 or 4")
                key = rest.upper()
            elif word == "PRIO":
                if rest not in ("0", "1", "2", "3", "4"):
                    raise ConfigError("PRIO must be 0 to 4")
                prio = int(rest)
            elif word in ("FILE", "MATCH", "PATH"):
                if not re.fullmatch(r'"[^"]*"(\s+"[^"]*")*', rest):
                    raise ConfigError('%s needs text in "quotes"' % word)
                values = re.findall(r'"([^"]*)"', rest)
                if word == "PATH":
                    if to_petscii(values[0]) != DEFAULT_PATH:
                        raise ConfigError("the plugin directory is always 1//PLUGINS/: here")
                elif word == "FILE":
                    file = check_file_name(values[0], len(values))
                else:
                    if file is None:
                        raise ConfigError("MATCH needs a FILE line before it")
                    if key is None:
                        raise ConfigError("MATCH needs a KEY line before it")
                    for value in values:
                        entries.append(Entry(key, prio, file, check_pattern(value), number))
            else:
                raise ConfigError("unknown command %s" % word)
        except ConfigError as e:
            problems.append((number, str(e)))
    return entries, problems


def check_file_name(name, count=1):
    if count != 1:
        raise ConfigError("FILE takes one name")
    raw = to_petscii(name)
    if not raw or len(raw) > 16:
        raise ConfigError("a plugin file name has 1 to 16 characters")
    if raw[0] == 0x3D:
        raise ConfigError("a plugin file name can't start with =")
    if "{" in name or re.search(r'[\\/:*?"<>|,]', name):
        raise ConfigError("this character can't be used in a plugin file name")
    return raw


def check_pattern(text):
    raw = to_petscii(text)
    if not raw:
        raise ConfigError("an empty pattern would end the config")
    if len(raw) > 31:  # manusr-gen's buffer; a name and type have 20 at most
        raise ConfigError("a pattern has 31 characters at most")
    return raw


def registry_file(text):
    """The config as a PLUGINS/REGISTRY file for manusr-gen on the C64: PETSCII, CR."""
    out = bytearray()
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(";"):  # comments may hold anything
            out += bytes(ord(c.upper()) if " " <= c <= "~" else 0x3F for c in line)
        else:
            out += to_petscii(line)
        out.append(13)
    return bytes(out)


def config_from_registry(data):
    lines = data.replace(b"\r\n", b"\r").replace(b"\n", b"\r").split(b"\r")
    return "\n".join(from_petscii(line) for line in lines).strip() + "\n"


# --- MAN,USR ---------------------------------------------------------------

def order_entries(configs):
    """The entries of [(name, entries)] per key, in the order the manager tries them:
    priority first, then config name, then their order in the config."""
    configs = sorted(configs, key=lambda c: to_petscii(c[0]))
    flat = [e for _, entries in configs for e in entries]
    return {key: sorted((e for e in flat if e.key == key), key=lambda e: -e.prio)
            for key in KEYS}


def compile_man_usr(by_key):
    out = bytearray(b"  " + DEFAULT_PATH + b"\0")
    for key in KEYS:
        for e in by_key[key]:
            out += e.file + b"\0" + e.pattern + b"\0"
        out += b"=\0"
    return bytes(out + b"\0")


def _wild(pattern, value):
    regex = b"".join(b".*" if c == 0x2A else b"." if c == 0x3F else re.escape(bytes([c]))
                     for c in pattern)
    return re.fullmatch(regex, value, re.S) is not None


def matches(pattern, name, ftype):
    """As the manager does: NAME,TYPE; without a comma any type matches."""
    want_name, comma, want_type = pattern.partition(b",")
    return _wild(want_name, name) and (not comma or _wild(want_type, ftype))


def try_name(by_key, text):
    """What each key would start for a file NAME or NAME,TYPE: {key: Entry or None}."""
    name, comma, ftype = text.strip().rpartition(",")
    if not comma:
        name, ftype = text.strip(), "prg"
    name, ftype = to_petscii(name), to_petscii(ftype)
    return {key: next((e for e in by_key[key] if matches(e.pattern, name, ftype)), None)
            for key in KEYS}


def hides(first, second):
    """True when nothing the second pattern matches gets past the first one."""
    n1, c1, t1 = first.partition(b",")
    n2, c2, t2 = second.partition(b",")
    name = n1 == n2 or n1 == b"*"
    ftype = not c1 or t1 == b"*" or (bool(c2) and t1 == t2)
    return name and ftype


def hidden_entries(by_key):
    """[(entry that can never start, the entry before it that takes its files)]"""
    out = []
    for key in KEYS:
        for i, e in enumerate(by_key[key]):
            before = next((b for b in by_key[key][:i] if hides(b.pattern, e.pattern)), None)
            if before:
                out.append((e, before))
    return out


# --- plugin releases -------------------------------------------------------

def split_type(base):
    """'sid,prg' or 'sid.prg' -> ('sid', 'prg'); 'sid v5e' -> ('sid v5e', '')"""
    hit = re.fullmatch(r"(.+?)[,.]([A-Za-z0-9]{1,3})", base)
    return (hit.group(1), hit.group(2).lower()) if hit else (base, "")


def version_of(name):
    """The version in a file name, for comparing: 'vd64-plugin-0.18' -> ((0, 18), '')"""
    hits = re.findall(r"[_\- ]v?(\d+(?:\.\d+)*)([a-z]?)", name.lower())
    return (tuple(int(n) for n in hits[-1][0].split(".")), hits[-1][1]) if hits else ((), "")


def family_of(zip_name):
    """The file name without its version: the same for all versions of a plugin."""
    stem = os.path.splitext(zip_name)[0].lower()
    stem = re.sub(r"[_\- ]v?\d+(\.\d+)*[a-z]?(?=$|[_\- ])", "", stem)
    return re.sub(r"[_\- ]+", " ", stem).strip()


class Release:
    """A plugin release: one zip in the plugins folder."""

    def __init__(self, path, defaults):
        self.path = path
        self.zip_name = os.path.basename(path)
        self.version = version_of(os.path.splitext(self.zip_name)[0])
        self.plugins = {}  # PETSCII name -> (load address, data)
        self.docs = {}  # file name in plugins/docs -> data
        registry = {}
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                if info.is_dir() or info.file_size > MAX_FILE or info.flag_bits & 1:
                    continue
                parts = info.filename.replace("\\", "/").split("/")
                folders = [p.lower() for p in parts[:-1]]
                if any(f in ("src", "source", "samples", "utils", "manusr") for f in folders):
                    continue
                name, ftype = split_type(parts[-1])
                if "registry" in folders:
                    registry[name.lower()] = config_from_registry(z.read(info))
                elif ftype in ("", "prg") and "docs" not in folders:
                    self._add_plugin(name, z.read(info))
                elif ftype in ("txt", "seq") and "source" not in name.lower() and name != "src":
                    self.docs[parts[-1]] = z.read(info)
        found = sorted({d for f in self.plugins for d in defaults.by_file.get(f, ())})
        if len(registry) == 1:
            self.id = next(iter(registry))
        elif not registry and len(found) == 1:
            self.id = found[0]
        else:
            self.id = re.sub(r"[^a-z0-9]+", " ", os.path.splitext(self.zip_name)[0].lower()).strip()[:16]
        if registry:
            self.default_config = "".join(registry[n] for n in sorted(registry))
        elif found:
            self.default_config = "".join(defaults.text[d] for d in found)
        else:
            self.default_config = self._template()
        self.default_config = self._only_included(self.default_config)
        if self.id in PRIORITY:
            self.default_config = re.sub(r"(?m)^PRIO \d", "PRIO %d" % PRIORITY[self.id],
                                         self.default_config)
        self.docs = {self._doc_name(n): d for n, d in self.docs.items()}

    def _add_plugin(self, name, data):
        address = int.from_bytes(data[:2], "little")
        if len(data) < 16 or address not in (PROGRAM, DRIVER):
            return
        name = re.sub(r" v\d[\w.]*$", "", name.lower())
        name = RENAME.get(name, name)
        try:
            self.plugins[check_file_name(name)] = (address, data)
        except ConfigError:
            pass

    def _doc_name(self, name):
        """note.txt and plugins.txt say nothing in a shared folder: name them after the plugin."""
        base, ftype = split_type(name)
        if base.lower() in ("note", "plugins"):
            base = self.id + " plugin"
        return "%s,%s" % (base[:16], ftype)

    def _template(self):
        lines = [";", ";NO CONFIG IS KNOWN FOR THIS RELEASE.",
                 ";CHOOSE A KEY AND PATTERNS, AND REMOVE THE ; MARKS", ";", "PRIO 2"]
        for name in self.plugins:
            text = from_petscii(name)
            lines += [';FILE "%s"' % text, ";KEY 3", ';MATCH "*.%s" "*,%s"' % (text[:3], text[:3])]
        return "\n".join(lines) + "\n"

    def _only_included(self, text):
        """Without the FILE blocks of plugins this release doesn't have (VD64 0.03
        has no VDFI, for example)."""
        out, keep = [], True
        for line in text.splitlines():
            hit = re.match(r'\s*FILE\s+"([^"]*)"', line, re.I)
            if hit:
                keep = to_petscii(hit.group(1)) in self.plugins
            if keep or not re.match(r"\s*(FILE|MATCH)\b", line, re.I):
                out.append(line)
        return "\n".join(out).strip("\n") + "\n"

    @property
    def for_old_idedos(self):
        return self.id == "vd64" and self.version < ((0, 5), "")

    @property
    def note(self):
        if self.id == "vd64":
            return "For IDEDOS 0.90 only." if self.for_old_idedos else "Needs IDEDOS 0.91; use 0.03 on 0.90."
        return NOTES.get(self.id, "")


def carry_config(text, old, new):
    """An edited config for a new version of the plugin. Plugin files that the old
    version didn't have are added as comments, for the user to switch on."""
    added = set(new.plugins) - set(old.plugins)
    entries = [e for e in parse_config(new.default_config)[0] if e.file in added]
    if entries:
        text = text.rstrip() + "\n;\n;NEW IN %s, REMOVE THE ; MARKS TO USE IT\n" % new.zip_name
        for e in entries:
            text += ';FILE "%s"\n;KEY %s\n;MATCH "%s"\n' % (
                from_petscii(e.file), e.key, from_petscii(e.pattern))
    return text


class Defaults:
    """The configs in lib/defaults, for releases without a registry file."""

    def __init__(self, folder):
        self.text, self.by_file = {}, {}
        for name in sorted(os.listdir(folder)):
            if name.endswith(".txt"):
                with open(os.path.join(folder, name), encoding="utf-8") as f:
                    text = f.read()
                ident = name[:-4]
                self.text[ident] = text
                for e in parse_config(text)[0]:
                    self.by_file.setdefault(e.file, set()).add(ident)


# --- the project folder ----------------------------------------------------

class Project:
    """plugins/ (release zips), config/ (edited configs) and settings.json."""

    def __init__(self, folder):
        self.folder = folder
        self.plugins_dir = os.path.join(folder, "plugins")
        self.config_dir = os.path.join(folder, "config")
        self.settings_path = os.path.join(folder, "settings.json")
        os.makedirs(self.plugins_dir, exist_ok=True)
        os.makedirs(self.config_dir, exist_ok=True)
        self.defaults = Defaults(os.path.join(os.path.dirname(os.path.abspath(__file__)), "defaults"))
        self.enabled, self.docs, self.check_at_start = {}, True, True
        self.site_dates = {}  # zip name -> its date on the site when it was downloaded
        self.news = []  # what the last scan did with new releases
        import functionkeys  # here, because it uses this module
        self.functionkeys = functionkeys
        self.keys, self.boot_in_zip = list(functionkeys.DEFAULTS), False  # F1 to F8: (text, RETURN)
        self._load_settings()
        self.releases, self.bad = [], []
        self.scan()

    def _load_settings(self):
        try:
            with open(self.settings_path, encoding="utf-8") as f:
                data = json.load(f)
            self.enabled = {str(k): bool(v) for k, v in data.get("enabled", {}).items()}
            self.docs = bool(data.get("docs", True))
            self.check_at_start = bool(data.get("check_at_start", True))
            self.site_dates = {str(k): str(v) for k, v in data.get("site_dates", {}).items()}
            keys = [(str(text), bool(enter)) for text, enter in data.get("function_keys", ())]
            if len(keys) == 8:
                self.keys, self.boot_in_zip = keys, bool(data.get("boot_in_zip", False))
        except (OSError, ValueError, AttributeError, TypeError):
            pass

    def save_settings(self):
        _write(self.settings_path, json.dumps({
            "enabled": self.enabled, "docs": self.docs, "check_at_start": self.check_at_start,
            "site_dates": self.site_dates, "function_keys": self.keys,
            "boot_in_zip": self.boot_in_zip}, indent=2, sort_keys=True).encode())

    def scan(self):
        """Read the zips in plugins/. New plugins are ticked when they fit and don't clash;
        a new version takes the place of the one before it."""
        self.releases, self.bad, self.news = [], [], []
        for name in sorted(os.listdir(self.plugins_dir), key=str.lower):
            if name.lower().endswith(".zip"):
                try:
                    release = Release(os.path.join(self.plugins_dir, name), self.defaults)
                except (OSError, zipfile.BadZipFile, NotImplementedError, RuntimeError) as e:
                    self.bad.append((name, str(e)))
                    continue
                if release.plugins:
                    self.releases.append(release)
                else:
                    self.bad.append((name, "no manager plugin in it"))
        self.releases.sort(key=lambda r: (r.id, [-n for n in r.version[0]]))
        known = [r for r in self.releases if r.zip_name in self.enabled]
        for r in sorted(self.releases, key=lambda r: r.version, reverse=True):
            if r.zip_name not in self.enabled:
                self.enabled[r.zip_name] = False
                before = [k for k in known if k.id == r.id]
                if before:
                    self._new_version(r, max(before, key=lambda k: k.version))
                elif r.id not in NOT_BY_DEFAULT and parse_config(self.config(r))[0] \
                        and not self.clashes(r) and not self._tick_if_fits(r):
                    self.news.append("%s is not ticked: it doesn't fit in the config" % r.zip_name)

    def _tick_if_fits(self, release):
        self.enabled[release.zip_name] = True
        if len(self.result().man_usr) > MAX_MAN_USR:
            self.enabled[release.zip_name] = False
        return self.enabled[release.zip_name]

    def _new_version(self, new, old):
        """Let a new version replace old, the newest one until now, with its config. An
        older version that was chosen on purpose stays, and an unticked plugin unticked."""
        if new.version <= old.version or not self.is_enabled(old) or old.for_old_idedos:
            return
        if any(r is not old for r in self.clashes(new)):
            self.news.append("%s is not ticked: another plugin has the same files" % new.zip_name)
            return
        carried = self.is_edited(old) and not self.is_edited(new)
        if carried:
            self.set_config(new, carry_config(self.config(old), old, new))
        self.enabled[old.zip_name] = False
        if self._tick_if_fits(new):
            self.news.append("%s replaces %s%s" % (new.zip_name, old.zip_name,
                                                   ", with your config" if carried else ""))
        else:
            self.enabled[old.zip_name] = True
            self.news.append("%s is not ticked: it doesn't fit in the config, %s stays" % (
                new.zip_name, old.zip_name))

    def is_enabled(self, release):
        return self.enabled.get(release.zip_name, False)

    def clashes(self, release):
        """Ticked releases that are the same plugin or have a file of the same name."""
        return [r for r in self.releases if r is not release and self.is_enabled(r)
                and (r.id == release.id or set(r.plugins) & set(release.plugins))]

    def enable(self, release, on):
        """Tick a release; the ones it replaces are unticked and returned."""
        replaced = self.clashes(release) if on else []
        for r in replaced:
            self.enabled[r.zip_name] = False
        self.enabled[release.zip_name] = on
        self.save_settings()
        return replaced

    # Each release has its own config file, so another version starts from its own default
    def config_path(self, release):
        return os.path.join(self.config_dir, os.path.splitext(release.zip_name)[0] + ".txt")

    def is_edited(self, release):
        return os.path.exists(self.config_path(release))

    def config(self, release):
        try:
            with open(self.config_path(release), encoding="utf-8-sig") as f:
                return f.read()
        except FileNotFoundError:
            return release.default_config

    def set_config(self, release, text):
        """Keep an edited config; one equal to the default needs no file."""
        text = text.rstrip() + "\n"
        if text == release.default_config:
            if self.is_edited(release):
                os.remove(self.config_path(release))
        else:
            _write(self.config_path(release), text.encode("utf-8"))

    def result(self):
        return Result(self)


class Result:
    """MAN,USR as the ticked releases make it, with everything wrong with it."""

    def __init__(self, project):
        self.releases = [r for r in project.releases if project.is_enabled(r)]
        self.docs = project.docs
        self.errors, self.warnings, self.configs = [], [], []
        used = {}
        self.text = {r: project.config(r) for r in self.releases}
        for r in self.releases:
            entries, problems = parse_config(self.text[r])
            self.errors += ["%s, line %d: %s" % (r.id, n, m) for n, m in problems]
            missing = sorted({e.file for e in entries} - set(r.plugins))
            self.errors += ["%s: %s has no plugin file %s" % (r.id, r.zip_name, from_petscii(f))
                            for f in missing]
            unused = sorted(set(r.plugins) - {e.file for e in entries})
            if not entries:
                self.warnings.append("%s: no key starts it" % r.id)
            elif unused and r.id != "vi65":  # its files are one editor in several widths
                self.warnings.append("%s: no key starts %s" % (
                    r.id, ", ".join(from_petscii(f) for f in unused)))
            self.configs.append((r.id, entries))
            for f in r.plugins:
                if f in used:
                    self.errors.append("%s is in both %s and %s" % (
                        from_petscii(f), used[f].zip_name, r.zip_name))
                used[f] = r
        self.by_key = order_entries(self.configs)
        self.man_usr = compile_man_usr(self.by_key)
        for e, before in hidden_entries(self.by_key):
            self.warnings.append('Key %s: %s "%s" never starts, %s "%s" comes first' % (
                e.key, from_petscii(e.file), from_petscii(e.pattern),
                from_petscii(before.file), from_petscii(before.pattern)))
        if len(self.man_usr) > MAX_MAN_USR:
            self.errors.append("The config is %d bytes too big for the file manager: untick "
                               "plugins or remove patterns" % (len(self.man_usr) - MAX_MAN_USR))
        self.boot = None  # BOOT,PRG with the function keys, when it goes in the zip
        if project.boot_in_zip:
            errors, warnings = project.functionkeys.problems(project.keys)
            self.errors += errors
            self.warnings += warnings
            if not errors:
                self.boot = project.functionkeys.make_boot(project.keys)

    def files(self):
        """{name in the zip: data}, named as FUSECFS and IDEserv expect them."""
        out = {"man,usr": self.man_usr}
        if self.boot:
            out["boot,prg"] = self.boot
        for r in self.releases:
            for name, (_, data) in r.plugins.items():
                out["plugins/%s,prg" % from_petscii(name).lower()] = data
            out["plugins/registry/%s,seq" % r.id] = registry_file(self.text[r])
            if self.docs:
                out.update(("plugins/docs/" + n.lower(), d) for n, d in r.docs.items())
        return out

    def write_zip(self, path):
        if self.errors:
            raise ConfigError("\n".join(self.errors))
        if not self.releases:
            raise ConfigError("No plugin is ticked")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in sorted(self.files().items()):
                z.writestr(name, data)
        _write(path, buffer.getvalue())


def _write(path, data):
    """Write a file whole or not at all."""
    part = path + ".part"
    with open(part, "wb") as f:
        f.write(data)
    os.replace(part, path)


# --- downloads -------------------------------------------------------------

class Download:
    def __init__(self, url, title, text):
        self.url, self.title, self.text = url, title, text
        self.zip_name = urllib.parse.unquote(url.rsplit("/", 1)[1])
        self.date = ""  # of the file on the site: YYYY-MM-DD HH:MM


def _get(url):
    request = urllib.request.Request(url, headers={"User-Agent": "ideplugintool/" + VERSION})
    with urllib.request.urlopen(request, timeout=30) as reply:
        data = reply.read(MAX_DOWNLOAD + 1)
    if len(data) > MAX_DOWNLOAD:
        raise OSError("%s is too big" % url)
    return data


def parse_download_page(page):
    plain = lambda t: re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", t))).replace("\xad", "").strip()
    out = []
    for link, title, text in re.findall(
            r'<a href="(site/Tools/Plugins/[^"/]+\.zip)"[^>]*>(.*?)</a>\s*<td>(.*?)<td>', page, re.S):
        d = Download(urllib.parse.urljoin(DOWNLOAD_PAGE, html.unescape(link)), plain(title), plain(text))
        if re.fullmatch(r"[\w.\-+ ()]+\.zip", d.zip_name):  # it becomes a file name here
            out.append(d)
    return out


def list_downloads():
    found = parse_download_page(_get(DOWNLOAD_PAGE).decode("utf-8", "replace"))
    if not found:
        raise OSError("no plugins found on %s" % DOWNLOAD_PAGE)
    try:
        dates = parse_dates(_get(DATES_PAGE).decode("utf-8", "replace"))
    except OSError:  # only changed files go unnoticed then
        dates = {}
    for d in found:
        d.date = dates.get(d.zip_name, "")
    return found


def parse_dates(page):
    return {urllib.parse.unquote(html.unescape(name)): date for name, date in re.findall(
        r'<a href="([^"/]+\.zip)">[^<]*</a>\s+(\d{4}-\d\d-\d\d \d\d:\d\d)', page)}


NEW, UPDATE, CHANGED, OLDER, HERE = "not downloaded", "update", "changed", "older version", "downloaded"


def download_states(downloads, project):
    """{zip name: NEW, UPDATE, CHANGED, OLDER or HERE} against the plugins folder."""
    newest = {}  # family -> its newest version here
    for name in os.listdir(project.plugins_dir):
        if name.lower().endswith(".zip"):
            family, version = family_of(name), version_of(os.path.splitext(name)[0])
            newest[family] = max(version, newest.get(family, version))
    states = {}
    for d in downloads:
        path = os.path.join(project.plugins_dir, d.zip_name)
        have = newest.get(family_of(d.zip_name))
        if os.path.exists(path):
            # a zip put there by hand: compare with when it was saved
            since = project.site_dates.get(d.zip_name) or time.strftime(
                "%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(path)))
            states[d.zip_name] = CHANGED if d.date > since else HERE
        elif have is None:
            states[d.zip_name] = NEW
        else:
            states[d.zip_name] = UPDATE if version_of(d.zip_name[:-4]) > have else OLDER
    return states


def fetch(download, folder):
    data = _get(download.url)
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise OSError("%s is not a zip file" % download.url)
    path = os.path.join(folder, download.zip_name)
    if os.path.exists(path):  # keep the one it replaces, out of the way of the scan
        os.makedirs(os.path.join(folder, "old"), exist_ok=True)
        os.replace(path, os.path.join(folder, "old", download.zip_name))
    _write(path, data)
