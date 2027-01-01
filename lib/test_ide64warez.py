#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for ide64warez.py and warez_gui.py, with a small web server of their own:
nothing is asked from the real site.

    python test_ide64warez.py
"""

import datetime
import gc
import http.server
import io
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import cfs_fsck  # noqa: E402
import hdd_copy  # noqa: E402
import ide64warez as warez  # noqa: E402
from test_cfs_image import demo_image  # noqa: E402
from test_pclink import remove_tree  # noqa: E402

ROW = ('<tr><td id="a_%d"><a href="site/Games/%s" translate="no">%s</a><td><b>Some&shy;body</b>'
       '<td>1 K%s<td>Me<wbr>/Us\n')
CHANGED = "Tue, 06 Jan 2004 15:02:40 GMT"


def zipped(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(zipfile.ZipInfo(name, (2004, 1, 6, 15, 2, 40)), data)
    return out.getvalue()


def t64(files):
    """A tape image whose end addresses are all wrong, as many are."""
    head = b"C64 tape image file".ljust(32, b"\0") + b"\0\1" + bytes([len(files), 0]) * 2
    head = head.ljust(64, b" ")
    at, slots, body = 64 + 32 * len(files), b"", b""
    for name, data in files:
        slots += bytes([1, 0x82]) + data[:2] + b"\xc6\xc3\0\0" + (at + len(body)).to_bytes(4, "little")
        slots += bytes(4) + name.ljust(16)
        body += data[2:]
    return head + slots + body


class Names(unittest.TestCase):
    def test_names_in_zips(self):
        for name, want in (("level 1,prg", (b"LEVEL 1", b"PRG")), ("a.title,prg", (b"A.TITLE", b"PRG")),
                           ("a0,", (b"A0", b"PRG")), ("01", (b"01", b"PRG")),
                           ("hi.prg", (b"HI", b"PRG")), ("info,txt", (b"INFO", b"TXT")),
                           ("c.b.docs", (b"C.B.DOCS", b"PRG")), ("x,s", (b"X", b"SEQ")),
                           ("{o", (b"\x5bO", b"PRG")), ("\x7fo", (b"\x5fO", b"PRG")),
                           ("docs {n0},prg", (b"DOCS \x5bN0\x5d", b"PRG")), ("a]", (b"A]", b"PRG")),
                           ("Spk", (b"\xd3PK", b"PRG")), ("a_b", (b"A\xa4B", b"PRG")),
                           (".prg", (b".PRG", b"PRG")), ("x,rel", (b"X", b"PRG")),
                           ("seventeen letters,prg", (b"SEVENTEEN LETTER", b"PRG"))):
            self.assertEqual(warez.zip_member_name(name), want, name)

    def test_t64_with_wrong_ends(self):
        files = [(b"ONE", b"\x01\x08" + b"a" * 700), (b"TWO", b"\x00\x40" + b"b" * 300)]
        self.assertEqual(warez.t64_files(t64(files)), [(n, b"PRG", d) for n, d in files])


class Site(unittest.TestCase):
    def setUp(self):
        self.zips = {
            "One.zip": zipped({"One/!one,prg": b"1" * 3000, "One/data/a]": b"2", "One/info,txt": b"3"}),
            "Loose.zip": zipped({"!loose": b"4", "!loose.txt": b"5"}),
            "loose.zip": zipped({"!other": b"6"}),
            "Pirates!.zip": zipped({"a": b"7"}),
            "Tape.zip": zipped({"tape.t64": t64([(b"!TAPE", b"\x01\x08tape"), (b"T,1", b"\0\1x")]),
                                "readme.txt": b"8"})}
        titles = ["One", "A Loose Game", "Another Loose", "Pirates!", "Tape"]
        self.apps = {"asm.zip": zipped({"asm,prg": b"a"}), "two.zip": zipped(
            {"one side.t64": t64([(b"!A", b"\1\x08a")]), "two side.t64": t64([(b"!A", b"\1\x08b")])}),
            "disk.zip": zipped({"boot,prg": b"c", "geos.d64": b"kept as it is"})}
        self.page = "<table><tr><th>menu</table><h2>...All...</h2><table>" + "".join(
            ROW % (i, name, title, "<br><strong>_New!_</strong>" if i == 1 else "")
            for i, (name, title) in enumerate(zip(list(self.zips), titles))) + (
            '<tr><td><a href="http://elsewhere.example/x.zip">X</a><td>n<td>1<td>m</table>')
        self.apps_page = "".join("<h2>...%s...</h2><table>%s</table>" % (kind, ROW % (9, name, name, ""))
                                 for kind, name in zip(("Assembler", "Misc", "Operating System"),
                                                       self.apps)) + (
            '<h2>...Misc...</h2><table><tr><td><a href="//c64os.com/">OS</a><td>n<td>-<td>m</table>')
        self.zips.update(self.apps)
        self.asked = []
        self.changed = CHANGED
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                name = self.path.rsplit("/", 1)[-1]
                test.asked.append(name)
                data = {"gamez": test.page.encode(), "appz": test.apps_page.encode()}.get(
                    name, test.zips.get(name))
                if data is None:
                    self.send_error(404)
                    return
                if self.headers.get("If-Modified-Since") == test.changed:
                    self.send_response(304)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Last-Modified", test.changed)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d/ide64warez/gamez" % self.server.server_port
        self.tmp = tempfile.mkdtemp(prefix="warez-")
        self.image = os.path.join(self.tmp, "ide64.hdd")
        demo_image(self.image)
        self.disk = hdd_copy.Disk(self.image)
        self.folder = os.path.join(self.tmp, "zips")
        self.lines = []
        patch = mock.patch.object(warez, "PAUSE", 0)
        patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self):
        gc.collect()  # a closed window's objects must go in this thread, not in a job's
        self.server.shutdown()
        self.server.server_close()
        self.disk.close()
        found = [x.message for x in cfs_fsck.Fsck(self.image).run() if x.level != "INFO"]
        remove_tree(self.tmp)
        self.assertEqual(found, [])

    def run_job(self, games=None, place=(b"SUB",), **options):
        job = warez.WarezJob(self.disk, log=self.lines.append, **options)
        job.run(games or warez.fetch_list(self.url), self.folder, place)
        return job

    def tree(self, place=(b"SUB",)):
        out = {}
        for e in self.disk.folder(place).entries():
            if e.is_dir:
                out.update({(e.name,) + k: v for k, v in self.tree(place + (e.name,)).items()})
            else:
                out[e.name, e.type_name] = self.disk.folder(place).open(e.index).read_all()
        return out

    def test_the_list(self):
        games = warez.fetch_list(self.url)
        self.assertEqual([g.title for g in games],
                         ["One", "A Loose Game", "Another Loose", "Pirates!", "Tape"])
        self.assertEqual((games[1].publisher, games[1].size, games[1].by, games[1].new),
                         ("Somebody", "1 K", "Me/Us", True))
        self.assertEqual({g.group for g in games}, {""})
        self.assertEqual([g.zip_name for g in games],
                         ["One.zip", "Loose.zip", "loose-2.zip", "Pirates!.zip", "Tape.zip"])
        self.assertTrue(all(g.url.startswith(self.url[:-5] + "site/Games/") for g in games))

    def test_everything_then_again(self):
        job = self.run_job()
        self.assertEqual((job.games, job.downloaded, job.errors), (5, 5, 0), self.lines)
        tree = self.tree()
        del tree[b"INNER", b"PRG"]
        self.assertEqual(tree, {
            (b"\xcfNE", b"!ONE", b"PRG"): b"1" * 3000, (b"\xcfNE", b"DATA", b"A]", b"PRG"): b"2",
            (b"\xcfNE", b"INFO", b"TXT"): b"3",
            (b"\xc1 \xccOOSE \xc7AME", b"!LOOSE", b"PRG"): b"4",
            (b"\xc1 \xccOOSE \xc7AME", b"!LOOSE", b"TXT"): b"5",
            (b"\xc1NOTHER \xccOOSE", b"!OTHER", b"PRG"): b"6",
            (b"\xd0IRATES!", b"A", b"PRG"): b"7",
            (b"\xd4APE", b"!TAPE", b"PRG"): b"\x01\x08tape", (b"\xd4APE", b"T\xa41", b"PRG"): b"\0\1x",
            (b"\xd4APE", b"README", b"TXT"): b"8"})
        before, self.asked = self.tree(), []
        for by_letter in (False, True):  # nothing twice, wherever it would go now
            job = self.run_job(by_letter=by_letter)
            self.assertEqual((job.games, job.there, job.downloaded), (0, 5, 0), self.lines)
        self.assertEqual(self.asked, ["gamez", "gamez"])
        self.assertEqual(self.tree(), before)

    def test_applications(self):
        apps = warez.fetch_list(self.url.replace("gamez", "appz"))
        self.assertEqual([(a.zip_name, a.group) for a in apps], [
            ("asm.zip", "Assembler"), ("two.zip", "Misc"), ("disk.zip", "Operating System")])
        job = self.run_job(apps, by_group=True)
        self.assertEqual((job.games, job.errors), (3, 0), self.lines)
        tree = self.tree()
        del tree[b"INNER", b"PRG"]
        misc = (hdd_copy.disk_name("Misc", True)[0], b"TWO.ZIP")
        system = (hdd_copy.disk_name("Operating System", True)[0], b"DISK.ZIP")
        self.assertEqual(tree, {
            (hdd_copy.disk_name("Assembler", True)[0], b"ASM.ZIP", b"ASM", b"PRG"): b"a",
            misc + (b"ONE SIDE", b"!A", b"PRG"): b"\1\x08a",
            misc + (b"TWO SIDE", b"!A", b"PRG"): b"\1\x08b",
            system + (b"BOOT", b"PRG"): b"c", system + (b"GEOS", b"D64"): b"kept as it is"})
        self.assertEqual(self.run_job(apps).there, 3)  # found in the folders by kind

    def test_two_games_of_one_title(self):
        self.page = self.page.replace("Another Loose", "A Loose Game")
        games = warez.fetch_list(self.url)
        for picked in (games[2:3], games[1:2], games[1:3]):  # one at a time, then both
            job = self.run_job(picked)
        self.assertEqual((job.games, job.there), (0, 2))
        self.assertEqual({e.name for e in self.disk.folder((b"SUB",)).entries()},
                         {b"INNER", b"\xccOOSE", b"LOOSE-2"})

    def test_twins_whose_names_shorten_alike(self):
        page = "<table>%s</table>" % "".join(
            ROW % (n, name, "Poker", "") for n, name in enumerate(("Hollywood_Poker_Pro.zip",
                                                                   "HollywoodPokerPro.zip")))
        names = [warez.folder_name(g, None) for g in warez.parse_list(page)]
        self.assertEqual(len(set(names)), 2)

    def test_the_root_is_not_filled(self):
        before = {e.name for e in self.disk.folder(()).entries()}
        apps = warez.fetch_list(self.url.replace("gamez", "appz"))
        for there in (0, 1):  # the second time finds them in the same folders
            self.assertEqual(self.run_job(place=()).there, 5 * there)
            self.assertEqual(self.run_job(apps, place=()).there, 3 * there)
        self.assertEqual({e.name for e in self.disk.folder(()).entries()} - before,
                         {b"IDE64 WAREZ", b"IDE64 APPZ"})
        self.assertEqual(len(list(self.disk.folder((b"IDE64 WAREZ",)).entries())), 5)
        self.run_job(apps, place=(), into_root=True)
        self.assertIn(b"ASM.ZIP", {e.name for e in self.disk.folder(()).entries()})
        self.assertEqual([warez.is_root(p) for p in ((), (2,), (2, b"A"), (b"A",))],
                         [True, True, False, False])

    def test_what_is_new(self):
        day = datetime.date(2027, 1, 1)
        later = day + datetime.timedelta(days=10)
        games = warez.fetch_list(self.url)
        for game in games:
            game.new = False
        known = {}
        warez.learn(known, games[:3], day)

        def new(today):
            return [g.zip_name for g in games if warez.is_new(known, g, self.folder, today)]
        self.assertEqual(new(day), [])  # the first list: nothing to compare with
        warez.learn(known, games, later)
        self.assertEqual(new(later), [g.zip_name for g in games[3:]])
        warez.learn(known, games[:1], later)  # a shorter list forgets nothing
        warez.learn(known, games, later + datetime.timedelta(days=1))
        self.assertEqual(new(later + datetime.timedelta(days=30)), new(later))
        self.assertEqual(new(later + datetime.timedelta(days=31)), [])
        self.run_job(games[3:4], place=None)  # downloaded: not new any more
        self.assertEqual(new(later), [games[4].zip_name])
        games[0].new = True  # the site says so
        self.assertEqual(new(later), [games[0].zip_name, games[4].zip_name])

    def ticks(self, window):
        """Everything is ticked at first; one click, the filter, the button."""
        def button():
            return str(window.all_button.cget("text"))

        self.assertEqual((len(window.selected()), button()), (5, "Untick all"))
        first = window.tree.get_children()[0]
        end = time.time() + 2
        while window.tree.winfo_height() < 50 and time.time() < end:
            window.top.update()
            time.sleep(0.01)
        if window.tree.winfo_height() >= 50:
            x, y, w, h = window.tree.bbox(first, "size")
            window.tree.event_generate("<Button-1>", x=x + 3, y=y + 3)
        else:  # a hidden Windows session (ssh) draws no windows: nothing to click on
            with mock.patch.object(window.tree, "identify_region", lambda x, y: "cell"), \
                    mock.patch.object(window.tree, "identify_row", lambda y: first):
                window._click(mock.Mock(state=0))
        self.assertEqual((len(window.selected()), button()), (4, "Tick all"))
        self.assertTrue(window.tree.item(first, "text").startswith("\u2610"))
        window.filter.set("loose")  # only what is in sight counts
        self.assertEqual((len(window.selected()), button()), (2, "Untick all"))
        window.all_button.invoke()
        self.assertEqual((window.selected(), button()), ([], "Tick all"))
        self.assertTrue(window.get_button.instate(["disabled"]))
        window.filter.set("")
        self.assertEqual(len(window.selected()), 2)  # the ticks are remembered
        window.section.set("Applications")
        window.load()
        self.assertEqual(button(), "Untick all")
        window.section.set("Games")
        window.load()
        self.assertEqual(len(window.selected()), 2)
        window.all_button.invoke()
        self.assertEqual((len(window.selected()), button()), (5, "Untick all"))

    def test_the_window_shows_what_is_new(self):
        try:
            import tkinter as tk
            import warez_gui
            root = tk.Tk()
        except (ImportError, tk.TclError):
            self.skipTest("no display")
        self.addCleanup(root.destroy)
        settings = {"games_folder": self.folder, "games_by_letter": False,
                    "apps_folder": self.folder, "apps_by_group": True}
        apps_url = self.url.replace("gamez", "appz")

        root.update()  # a window of an undrawn parent isn't drawn either

        def opened():
            window = warez_gui.GamesWindow(root, settings, "/Main", False)
            end = time.time() + 10
            while len(window.lists) < 2 and time.time() < end:
                root.update()
                time.sleep(0.01)
            return window, [str(b.cget("text")) for b in window.section_buttons.values()]

        with mock.patch.object(warez, "LIST_URL", self.url), \
                mock.patch.object(warez, "APPS_URL", apps_url):
            window, texts = opened()
            self.assertEqual(texts, ["Games (1 new)", "Applications"])  # marked by the site
            window.top.destroy()
            self.apps_page += "<h2>...Misc...</h2><table>%s</table>" % (
                ROW % (9, "Fresh.zip", "Fresh", ""))
            window, texts = opened()
            self.assertEqual(texts, ["Games (1 new)", "Applications (1 new)"])
            window.section.set("Applications")
            window.only_new.set(True)
            window.load()
            self.assertEqual([g.zip_name for g in window.selected()], ["Fresh.zip"])
            window.only_new.set(False)
            window.section.set("Games")
            window.load()
            self.ticks(window)
            window.top.destroy()

    def test_the_window_asks_about_the_root(self):
        try:
            import tkinter as tk
            import warez_gui
            root = tk.Tk()
        except (ImportError, tk.TclError):
            self.skipTest("no display")
        self.addCleanup(root.destroy)
        settings = {"games_folder": self.folder, "games_by_letter": False}
        with mock.patch.object(warez, "fetch_list", lambda url: []):
            for at_root, answer, expected in (
                    (True, None, None), (True, True, False), (True, False, True),
                    (False, None, False)):
                window = warez_gui.GamesWindow(root, settings, "/Main", at_root)
                window.selected = lambda: ["a game"]
                self.assertEqual(window.goes_to.get(), "Copy to: /Main" +
                                 ("/ide64 warez" if at_root else ""))
                with mock.patch.object(warez_gui.messagebox, "askyesnocancel",
                                       return_value=answer) as asked:
                    window.copy_button.state(["!disabled"])
                    window.copy_button.invoke()
                self.assertEqual(asked.called, at_root)
                self.assertEqual(window.result and window.result[3]["into_root"], expected)
                if window.result is None:
                    window.top.destroy()

    def test_application_named_as_its_kind(self):
        apps = warez.fetch_list(self.url.replace("gamez", "appz"))
        apps[1].title = "Misc"
        job = self.run_job(apps, by_group=True)
        self.assertEqual((job.games, job.there, job.errors), (3, 0, 0), self.lines)
        self.assertEqual((self.run_job(apps, by_group=True).there, self.run_job(apps).there), (3, 3))

    def test_plugins_go_by_their_titles(self):
        self.zips["One.zip"] = zipped({"plugins/x,prg": b"1"})
        self.run_job(warez.fetch_list(self.url)[:1])
        self.assertEqual(self.tree()[b"\xcfNE", b"X", b"PRG"], b"1")

    def test_newer_zips(self):
        games = warez.fetch_list(self.url)
        self.run_job(games, place=None)
        self.assertEqual(self.run_job(games, place=None, update=True).downloaded, 0)
        self.changed = "Wed, 07 Jan 2026 15:02:40 GMT"
        self.zips["One.zip"] = zipped({"x": b"new"})
        job = self.run_job(games[:1], update=True)
        self.assertEqual((job.downloaded, job.games), (1, 1))
        self.assertEqual(self.tree()[b"\xcfNE", b"X", b"PRG"], b"new")

    def test_a_full_folder_goes_on_by_letter(self):
        with mock.patch.object(hdd_copy, "SPLIT_LIMIT", 3):  # INNER and two games
            job = self.run_job()
        self.assertEqual(job.games, 5)
        names = {e.name for e in self.disk.folder((b"SUB",)).entries()}
        self.assertEqual(names, {b"INNER", b"\xcfNE", b"\xc1 \xccOOSE \xc7AME", b"\xc1", b"\xd0",
                                 b"\xd4"})
        self.assertEqual(self.run_job().there, 5)

    def test_what_fails_leaves_nothing(self):
        free = self.disk.folder(()).blocks_free()
        self.zips["One.zip"] = b"<html>sorry</html>"
        self.zips["Pirates!.zip"] = zipped({"ok": b"x", "huge": bytes(9 << 20)})
        del self.zips["loose.zip"]
        job = self.run_job()
        self.assertEqual((job.games, job.errors), (2, 3), self.lines)
        self.assertNotIn(b"\xd0IRATES!", {e.name for e in self.disk.folder((b"SUB",)).entries()})
        self.assertEqual(sorted(os.listdir(self.folder)), ["Loose.zip", "Pirates!.zip", "Tape.zip"])
        folder = self.disk.folder((b"SUB",))
        hdd_copy.Job(self.disk).remove((b"SUB",), [e.index for e in folder.entries() if e.is_dir])
        self.assertEqual(self.disk.folder(()).blocks_free(), free)

    def test_cancel_takes_the_half_game_off(self):
        games = warez.fetch_list(self.url)
        self.run_job(games, place=None)
        job = warez.WarezJob(self.disk, log=self.lines.append)
        job.progress = lambda name, done: name == "!one,prg" and job.cancel.set()
        self.assertFalse(job.run(games, self.folder, (b"SUB",)))
        self.assertEqual(set(self.tree()), {(b"INNER", b"PRG")})

    def test_the_window(self):
        import tkinter as tk
        import warez_gui
        import hdd_gui
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest("no display: %s" % exc)
        app = hdd_gui.App(root, os.path.join(self.tmp, "s", "hddcopy.json"), self.image)
        app.settings["games_folder"] = self.folder
        app.place = (b"SUB",)
        app.show_disk()
        seen = []

        def drive(window):
            """Waits for the list, picks two games, presses the button."""
            if not window.games:
                root.after(50, drive, window)
                return
            if window.section.get() == "Games" and not seen:
                seen.append(len(window.selected()))
                window.section.set("Applications")
                window.load()
                root.after(50, drive, window)
                return
            if window.section.get() == "Applications":
                seen.append(len(window.selected()))
                window.section.set("Games")
                window.load()
            window.filter.set("loose")
            seen.extend(g.title for g in window.selected())
            places.append(window.goes_to.get())
            window.copy_button.invoke()

        places = []
        make = warez_gui.GamesWindow

        def opened(*args):
            window = make(*args)
            root.after(50, drive, window)
            return window

        with mock.patch.object(warez, "LIST_URL", self.url), \
                mock.patch.object(warez, "APPS_URL", self.url.replace("gamez", "appz")), \
                mock.patch.object(warez_gui, "GamesWindow", opened):
            app.get_games()
            end = time.time() + 20
            while app.job is not None and time.time() < end:
                root.update()
                time.sleep(0.01)
        self.assertEqual(seen, [5, 3, "A Loose Game", "Another Loose"])
        self.assertEqual({r[1] for r in app.hdd.rows.values()},
                         {"inner", "A Loose Game", "Another Loose"})
        app.disk.close()
        root.after_cancel(app.timer)
        root.destroy()


if __name__ == "__main__":
    unittest.main()
