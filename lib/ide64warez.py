#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Downloads the games and applications of the IDE64 Warez site
(https://singularcrew.hu/ide64warez/) and puts them on an IDE64 disk, each in a
folder of its own. warez_gui.py is the window for it. "Game" means both here.

The zips are kept in a folder on the PC, and a game that is there is not
downloaded again. They are unpacked straight into the disk image: on the way
over a Windows folder some names would be changed, and the games' loaders ask for
exact names. In the zips the names are written as IDE64 tools write them (fusecfs,
ideservd), not as in hdd_copy.disk_name:

- "level 1,prg" is LEVEL 1, type PRG; dots belong to the name;
- "level 1" and "level 1," are PRGs too;
- "level 1.prg" (and the others in DOT_TYPES) is LEVEL 1 with that type. The loaders in the
  zips that have such names ask for them without the .prg.

A zip that holds only a disk or tape image (.d64, .t64) and some text is unpacked
once more: the files in the image go to the disk, in a folder per image when there
are several.
"""

import datetime
import errno
import html.parser
import io
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from email.utils import parsedate_to_datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cbm_image  # noqa: E402
import hdd_copy  # noqa: E402
import pclink  # noqa: E402
from cfs_image import CfsError, CfsWriteError  # noqa: E402

SITE_URL = "https://singularcrew.hu/ide64warez/"
LIST_URL = "https://singularcrew.hu/ide64warez/gamez"
APPS_URL = "https://singularcrew.hu/ide64warez/appz"
# a zip takes this many times its size on the disk (measured with all of them)
GROWTH_GAMES, GROWTH_APPS = 1.45, 2.2
NEW_DAYS = 30  # an entry counts as new this long, or until it is downloaded
# in the root of a disk or partition they go into these folders, unless told otherwise
GAMES_FOLDER, APPS_FOLDER = b"IDE64 WAREZ", b"IDE64 APPZ"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; IDE64-ImageTool)"}
PAUSE = 0.2  # seconds between two downloads: the site is somebody's own server
TIMEOUT = 30
MAX_ZIP = 64 << 20
MAX_FILE = 16 << 20  # unpacked; the C64's files are far smaller
TEXTS = (".txt", ",txt", ".nfo", ".pdf", ".diz")
# extensions that are a type; any other dot is part of the name ("unzip v2.15")
DOT_TYPES = ("prg", "seq", "usr", "txt", "d64", "d71", "d81", "t64", "shi", "gif", "jpg")
SHORT_TYPES = {b"P": b"PRG", b"S": b"SEQ", b"U": b"USR"}


# --------------------------------------------------------------------------
# The list
# --------------------------------------------------------------------------

class Game:
    def __init__(self, title, url, publisher="", size="", by="", new=False, group=""):
        self.title = title
        self.url = url
        self.publisher = publisher
        self.size = size
        self.by = by
        self.new = new
        self.twin = None  # its folder, when another game in the list has the same title
        self.group = group  # the kind of an application: Assembler, Basic, ...
        self.zip_name = re.sub(r"[^\w.+\-() !&',]", "_",
                               urllib.parse.unquote(url.rsplit("/", 1)[-1])).lstrip(".")

    def __repr__(self):
        return "<%s, %s>" % (self.title, self.zip_name)


class _Table(html.parser.HTMLParser):
    """The rows of the list: a link to a zip, then publisher, size and by whom."""

    def __init__(self):
        html.parser.HTMLParser.__init__(self)
        self.rows = []
        self.cells = self.link = self.heading = None
        self.group = ""

    def handle_starttag(self, tag, attrs):
        if tag == "h2":
            self._end()
            self.heading = ""
        elif tag == "tr":
            self._end()
            self.cells, self.link = [], None
        elif tag == "td" and self.cells is not None:
            self.cells.append("")
        elif tag == "a" and self.cells is not None and len(self.cells) == 1:
            self.link = dict(attrs).get("href")
        elif tag == "br" and self.cells:
            self.cells[-1] += " "

    def handle_endtag(self, tag):
        if tag == "table":
            self._end()
        elif tag == "h2" and self.heading is not None:  # "...Assembler...", "...All..."
            self.group, self.heading = self.heading.strip(" ."), None
            if self.group == "All":
                self.group = ""

    def handle_data(self, data):
        if self.heading is not None:
            self.heading += data
        elif self.cells:
            self.cells[-1] += data

    def _end(self):
        if self.cells and self.link:
            self.rows.append((self.link, self.group, [" ".join(c.replace("\xad", "").split())
                                          for c in self.cells]))
        self.cells = None


def parse_list(page, base=LIST_URL):
    """The games of the page, in its order. Only zips from the site itself."""
    table = _Table()
    table.feed(page)
    table.close()
    table._end()
    games, seen, names = [], set(), set()
    for link, group, cells in table.rows:
        url = urllib.parse.urljoin(base, link)
        here, there = urllib.parse.urlsplit(base), urllib.parse.urlsplit(url)
        if (there.scheme, there.netloc) != (here.scheme, here.netloc) \
                or not there.path.lower().endswith(".zip") or url in seen:
            continue
        seen.add(url)
        cells += [""] * (4 - len(cells))
        size = cells[2].replace("_New!_", "").strip()
        game = Game(cells[0], url, cells[1], size, cells[3], "_New!_" in cells[2], group)
        # The_Running_Man.zip and The_running_man.zip are two games, and one file on Windows
        stem, n = os.path.splitext(game.zip_name)[0], 2
        while game.zip_name.lower() in names:
            game.zip_name = "%s-%d.zip" % (stem, n)
            n += 1
        names.add(game.zip_name.lower())
        games.append(game)
    titles = [game.title.lower() for game in games]
    taken = set()
    for game in games:
        if titles.count(game.title.lower()) > 1:
            title = os.path.splitext(game.zip_name)[0].replace("_", " ")
            first, n = hdd_copy.disk_name(title, folder=True)[0], 1
            game.twin = first
            while pclink._fold_case(game.twin) in taken:
                game.twin, n = hdd_copy._numbered(first, n), n + 1
            taken.add(pclink._fold_case(game.twin))
    return games


def _get(url, headers=None):
    url = urllib.parse.quote(url, safe=":/%?&=+,()!'~")
    return urllib.request.urlopen(
        urllib.request.Request(url, headers=dict(HEADERS, **(headers or {}))), timeout=TIMEOUT)


def fetch_list(url=LIST_URL):
    with _get(url) as r:
        games = parse_list(r.read(MAX_ZIP).decode("utf-8", "replace"), url)
    if not games:
        raise ValueError("there is nothing to download on %s: has the page changed?" % url)
    return games


# --------------------------------------------------------------------------
# Downloading
# --------------------------------------------------------------------------

def zip_path(folder, game):
    return os.path.join(folder, game.zip_name)


def room_needed(games):
    """About how many bytes games take on the disk, from the sizes in the list."""
    total = 0
    for game in games:
        m = re.match(r"([\d.]+)\s*([KM]?)", game.size)
        if m and m.group(1).count(".") <= 1 and m.group(1) != ".":
            total += float(m.group(1)) * {"": 1, "K": 1024, "M": 1 << 20}[m.group(2)] * (
                GROWTH_APPS if game.group else GROWTH_GAMES)
    return int(total)


def learn(known, games, today=None):
    """Notes in known (zip name -> the day it was first in the list, "" for those of
    the first list ever read) the entries that weren't in the list before."""
    today = "" if not known else (today or datetime.date.today()).isoformat()
    for game in games:
        known.setdefault(game.zip_name, today)


def is_new(known, game, folder, today=None):
    """New on the site: marked so there, or first seen in the last NEW_DAYS days, and
    its zip isn't in folder yet."""
    since = (today or datetime.date.today()) - datetime.timedelta(days=NEW_DAYS)
    return ((game.new or known.get(game.zip_name, "") >= since.isoformat())
            and not os.path.exists(zip_path(folder, game)))


def download(game, folder, update=False, check=lambda: None):
    """Gets a game's zip into folder: "new", "updated" or "have". update: asks the
    site whether it has a newer one than the one that is there."""
    path = zip_path(folder, game)
    have = os.path.exists(path)
    if have and not update:
        return "have"
    headers = {}
    if have:
        headers["If-Modified-Since"] = time.strftime(
            "%a, %d %b %Y %H:%M:%S GMT", time.gmtime(os.path.getmtime(path)))
    temp = path + ".part"
    try:
        with _get(game.url, headers) as r, open(temp, "wb") as f:
            modified = r.headers.get("Last-Modified")
            expected = r.headers.get("Content-Length")
            size = 0
            while True:
                check()
                data = r.read(1 << 16)
                if not data:
                    break
                size += len(data)
                if size > MAX_ZIP:
                    raise ValueError("the zip is too big")
                f.write(data)
        if expected and expected.isdigit() and int(expected) != size:
            raise ValueError("the download was cut short")
        if not zipfile.is_zipfile(temp):
            raise ValueError("what came is not a zip file")
        if modified:
            try:
                when = parsedate_to_datetime(modified).timestamp()
                os.utime(temp, (when, when))
            except (TypeError, ValueError):
                pass
        os.replace(temp, path)
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return "have"
        raise
    finally:
        if os.path.exists(temp):
            os.remove(temp)
    return "updated" if have else "new"


# --------------------------------------------------------------------------
# Unpacking
# --------------------------------------------------------------------------

def _petscii(text):
    """A name in a zip as PETSCII. Some of the zips have the five characters after Z
    ([ pound ] and the arrows, $5B-$5F) as { | } ~ and DEL, $20 higher: Burago Rally's
    files go on from "zo" with "{o", and {n0} is another zip's [n0]."""
    return bytes(ord(c) - 0x20 if "{" <= c <= "\x7f" else pclink.unicode_to_petscii(ord(c))
                 for c in text)


def zip_member_name(name):
    """(name, type) on the disk for a file name in a zip (see the top)."""
    if "," in name:
        base, ftype = name.rsplit(",", 1)
    else:
        base, ext = os.path.splitext(name)
        ftype = ext[1:]
        if not base or ftype.lower() not in DOT_TYPES:
            base, ftype = name, ""
    # cut, not shortened: a C64 cuts a longer name it asks for in the same way
    base = bytes(0xA4 if c in b"*?:=,\0" else c for c in _petscii(base or name)[:16])
    ftype = pclink._fold_case(_petscii(ftype[:3]))
    ftype = SHORT_TYPES.get(ftype, ftype) or b"PRG"
    if len(ftype) == 1 or ftype in hdd_copy.SPECIAL_TYPES or any(c in b"*?:=,<> " for c in ftype):
        ftype = b"PRG"
    return base, ftype


def _parts(info):
    return [p for p in info.filename.replace("\\", "/").split("/") if p not in ("", ".", "..")]


def game_files(z):
    """(files, folder) of a zip: [(folders, name, ZipInfo)], and the name of the one
    folder they are all in, None when there is none. That folder isn't in folders."""
    files = []
    for info in z.infolist():
        parts = _parts(info)
        if info.is_dir() or not parts or parts[0] == "__MACOSX":
            continue
        files.append((tuple(parts[:-1]), parts[-1], info))
    tops = {folders[:1] for folders, _, _ in files}
    if len(tops) == 1 and () not in tops:
        return [(f[1:], n, i) for f, n, i in files], tops.pop()[0]
    return files, None


def t64_files(data):
    """[(name, type, contents)] of a .t64 tape image. Its end addresses can be wrong
    (a well-known fault of old converters): where a file runs into the next one, or
    past the end, it is cut there."""
    if data[:3] != b"C64" or len(data) < 64:
        raise CfsError("not a T64 tape image")
    slots = int.from_bytes(data[34:36], "little")
    found = []
    for at in range(64, min(64 + slots * 32, len(data) - 31), 32):
        e = data[at:at + 32]
        start, end = (int.from_bytes(e[k:k + 2], "little") for k in (2, 4))
        offset = int.from_bytes(e[8:12], "little")
        if e[0] == 1 and 64 <= offset < len(data):
            found.append((offset, start, end or 0x10000, e[1], e[16:32].rstrip(b" \xa0\0")))
    edges = sorted({f[0] for f in found} | {len(data)})
    out = []
    for offset, start, end, kind, name in found:
        room = next(x for x in edges if x > offset) - offset
        size = min(end - start, room) if end > start else room
        out.append((name, b"SEQ" if kind & 7 == 1 else b"PRG",
                    bytes([start & 255, start >> 8]) + data[offset:offset + size]))
    return out


def image_kind(name):
    """t64, d64, d71 or d81 for the name of an image in a zip (x.d64 or x,d64), or None."""
    name = name.lower().replace(",", ".")
    return "t64" if name.endswith(".t64") else cbm_image.kind_of(name)


def image_files(name, data):
    """[(name, type, contents)] of a disk or tape image in a zip."""
    kind = image_kind(name)
    if kind == "t64":
        return t64_files(data)
    try:
        image = cbm_image.Image(data, kind)
        return [(e.name, e.type_name, image.read_file(e)) for e in image.entries()
                if e.closed and e.type_name in (b"PRG", b"SEQ", b"USR")]
    except cbm_image.ImageError as exc:
        raise CfsError("%s: %s" % (name, exc))


def members(files, z):
    """What goes to the disk: [(folders, shown name, name, type, size, key, source)]."""
    only_images = all(image_kind(n) or n.lower().endswith(TEXTS) for _, n, _ in files)
    several = sum(image_kind(n) is not None for _, n, _ in files) > 1
    out = []
    for parts, name, info in files:
        if info.file_size > MAX_FILE:
            raise CfsError("%s is too big" % name)
        if only_images and image_kind(name):
            if several:
                parts += (name[:-4],)
            for k, (cname, ftype, data) in enumerate(image_files(name, z.read(info))):
                cname = bytes(0xA4 if c in b"*?:=,\0" else c for c in cname) or b"\xa4"
                out.append((parts, hdd_copy.disk_text(cname), cname, ftype, len(data),
                            (info.header_offset, k), lambda data=data: io.BytesIO(data)))
        else:
            cname, ftype = zip_member_name(name)
            out.append((parts, name, cname, ftype, info.file_size, info.header_offset,
                        lambda info=info: z.open(info)))
    return out


def folder_name(game, inner):
    """A game's folder: the zip's own when its name fits, else the title. Two games of
    one title go by the names of their zips, and the 17 plugins whose folder is
    "plugins" by their titles. It mustn't depend on what else is picked: the folder
    tells whether the game is there."""
    if game.twin:
        return game.twin
    if inner and inner.lower() == "plugins":
        inner = None
    if inner and len(inner) <= 16:
        return hdd_copy.disk_name(inner, folder=True)[0]
    return hdd_copy.disk_name(game.title, folder=True)[0]


def is_root(place):
    """True for the root folder of a disk or of a partition."""
    return not any(isinstance(step, bytes) for step in place)


class WarezJob(hdd_copy.Job):
    """Downloads games and puts them on the disk. A game whose folder is there is
    left alone (it may hold high scores and saved games); one that can't be copied
    completely is taken off again."""

    def __init__(self, disk, **options):
        self.by_letter = options.pop("by_letter", False)
        self.by_group = options.pop("by_group", False)
        self.update = options.pop("update", False)
        self.into_root = options.pop("into_root", False)
        hdd_copy.Job.__init__(self, disk, **options)
        self.games = self.there = self.downloaded = 0
        self._names = {}  # a game's folder name -> its address

    def run(self, games, folder, place=None):
        """Downloads games into folder (a PC folder) and, with a place, copies them
        into that folder of the disk; from a root, into GAMES_FOLDER or APPS_FOLDER
        in it (made when it isn't there) unless into_root. True unless cancelled."""
        os.makedirs(folder, exist_ok=True)
        try:
            good = self._download_all(games, folder)
        except hdd_copy.Cancelled:
            self.log("Cancelled.")
            return False
        if place is None:
            return True
        return self._run(self._copy_games, good, folder, place)

    def _download_all(self, games, folder):
        good = []
        for i, game in enumerate(games):
            self._check()
            self.progress("%d of %d: %s" % (i + 1, len(games), game.title), 0)
            asked = self.update or not os.path.exists(zip_path(folder, game))
            try:
                if download(game, folder, self.update, self._check) != "have":
                    self.downloaded += 1
                good.append(game)
            except (OSError, ValueError) as exc:
                self.errors += 1
                self.log("Error: %s: not downloaded: %s" % (game.title, exc))
                if os.path.exists(zip_path(folder, game)):
                    good.append(game)  # the older one
            if asked and self.cancel.wait(PAUSE):
                raise hdd_copy.Cancelled()
        self.log("%d downloaded, %d were here already"
                 % (self.downloaded, len(good) - self.downloaded))
        return good

    def _copy_games(self, games, folder, place):
        target = self.disk.folder(place)
        if not hdd_copy.is_folder(target):
            raise CfsError("Open a partition first: nothing can go beside the partitions.")
        if is_root(place) and games and not self.into_root:
            target = self._sub(target, APPS_FOLDER if games[0].group else GAMES_FOLDER)
        present = {e.name for e in target.entries()}
        for game in games:
            self._check()
            if not self.by_letter and len(present) + self.games >= hdd_copy.SPLIT_LIMIT:
                self.by_letter = True
                self.log("The folder has %d entries: the rest go into folders by first letter"
                         % hdd_copy.SPLIT_LIMIT)
            try:
                self._game(game, zip_path(folder, game), target)
            except zipfile.BadZipFile as exc:
                self._failed(game.title, exc)
            except (OSError, CfsError, ValueError) as exc:
                self._failed(game.title, exc)
        self.log("%d copied, %d were on the disk already" % (self.games, self.there))

    def _sub(self, folder, cname):
        entry = hdd_copy.find(folder, cname, b"DIR")
        return folder.mkdir(cname) if entry is None else hdd_copy.sub_folder(folder, entry)

    def _game(self, game, path, target):
        with zipfile.ZipFile(path) as z:
            files, inner = game_files(z)
            if not files:
                raise CfsError("the zip is empty")
            # two zips with the same folder name: the second gets a number, the same
            # one wherever the games are put
            first, n = folder_name(game, inner), 1
            cname = first
            letter = hdd_copy.disk_name(hdd_copy.split_name(hdd_copy.disk_text(cname)),
                                        folder=True)[0]
            drawers = [letter]
            if game.group:
                drawers.insert(0, hdd_copy.disk_name(game.group, folder=True)[0])
            # the application "Plugins" is not the folder of that kind
            if pclink._fold_case(cname) in [pclink._fold_case(d) for d in drawers]:
                cname, n = hdd_copy._numbered(first, n), n + 1
            while self._names.setdefault(pclink._fold_case(cname), game.url) != game.url:
                cname = hdd_copy._numbered(first, n)
                n += 1
            places = [target]
            for drawer in drawers:
                entry = hdd_copy.find(target, drawer, b"DIR")
                if entry is not None:
                    places.append(hdd_copy.sub_folder(target, entry))
            if any(hdd_copy.find(place, cname, b"DIR") is not None for place in places):
                self.there += 1
                return
            parent = target
            if self.by_group and game.group or self.by_letter:
                parent = self._sub(target, drawers[0 if self.by_group else -1])
            newest = max(tuple(i.date_time) for _, _, i in files)
            try:
                files = members(files, z)
            except (RuntimeError, NotImplementedError) as exc:  # a password, odd packing
                raise CfsError("it can't be unpacked: %s" % exc)
            need = sum(hdd_copy.sectors_needed(f[4]) for f in files)
            if need * 2 > parent.image.blocks_free(parent.partition):
                raise CfsWriteError(errno.ENOSPC, game.title)
            done = self.files, self.bytes
            home = parent.mkdir(cname)
            try:
                self._unpack(files, game, home, newest)
            except BaseException:
                self.files, self.bytes = done
                errors = self.errors
                # takes the half copied game off, also when cancelled
                was, self.cancel = self.cancel, type(self.cancel)()
                self._remove(parent, hdd_copy.find(parent, cname, b"DIR"), ())
                self.cancel, self.files, self.errors = was, done[0], errors
                raise
            self.games += 1

    def _unpack(self, files, game, home, when):
        when = time.mktime(when + (0, 0, -1))
        folders = {(): home}
        counts = {}
        for member in files:
            counts[member[0]] = counts.get(member[0], 0) + 1
        for parts, n in counts.items():
            if n > hdd_copy.SPLIT_LIMIT:
                self.log("%s has a folder with %d files: not split, its loader needs them "
                         "together" % (game.title, n))
        for parts, name, first, ftype, size, key, source in files:
            for k in range(1, len(parts) + 1):
                if parts[:k] not in folders:
                    above = folders[parts[:k - 1]]
                    cname = hdd_copy.disk_name(parts[k - 1], folder=True)[0]
                    cname = self._free_name(above, cname, b"DIR", (game.url, parts[:k]))
                    folders[parts[:k]] = self._sub(above, cname)
            folder = folders[parts]
            cname = self._free_name(folder, first, ftype, (game.url, key))
            if cname != first:
                self.log("%s: %s is %s on the disk: another file has that name"
                         % (game.title, name, hdd_copy.pc_name(cname, ftype)))
            try:
                self._store(name, cname, ftype, size, when, source, folder)
            except (RuntimeError, NotImplementedError) as exc:  # a password, odd packing
                raise CfsError("%s can't be unpacked: %s" % (name, exc))
