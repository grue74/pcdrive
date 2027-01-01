# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests of the file manager plugins: python test_plugins.py   (no network; makes its
own small releases)"""

import io
import os
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import functionkeys as fk  # noqa: E402
import plugincore as core  # noqa: E402

PRG = b"\x00\x10" + b"\x4c" * 30
DRV = b"\x00\xd0" + b"\x4c" * 30


class Matching(unittest.TestCase):
    """What IDEDOS 0.91 beta 1160 did in VICE with the file TEST.SID,PRG."""

    def test_patterns(self):
        for pattern, hit in ((b"TEST.SID", 1), (b"TEST.SID,PRG", 1), (b"*.SID", 1), (b"*,PRG", 1),
                             (b"*,SID", 0), (b"*", 1), (b"*,P*", 1), (b"*,P?G", 1), (b"*,P", 0),
                             (b"TEST", 0), (b"TEST*", 1), (b"T??T.SID", 1), (b"T*T*D", 1),
                             (b"*S*", 1), (b"*X*", 0), (b"?????????", 0), (b"*.\xd3\xc9\xc4", 0),
                             (b"*SID,PRG", 1), (b"*.SID,*", 1), (b"*?SID", 1), (b"*TEST.SID", 1),
                             (b"TEST.SID*", 1)):
            self.assertEqual(core.matches(pattern, b"TEST.SID", b"PRG"), bool(hit), pattern)


class Config(unittest.TestCase):
    def test_petscii(self):
        self.assertEqual(core.to_petscii("{81}pic ? *"), b"\x81PIC ? *")
        self.assertEqual(core.to_petscii("vp00"), b"VP00")
        for data in (bytes(range(1, 256)),):
            self.assertEqual(core.to_petscii(core.from_petscii(data)), data)
        for bad in ("{", "{0}", "{00}", "\u00e4"):
            self.assertRaises(core.ConfigError, core.to_petscii, bad)

    def test_problems(self):
        for text in ('MATCH "*"', 'FILE "A"\nMATCH "*"', "KEY 5", "PRIO 9", 'KEY 3\nFILE "A"\nMATCH ""',
                     'FILE "A/B"', 'FILE "=A"', 'FILE "ABCDEFGHIJKLMNOPQ"', "FILE A", "NONSENSE",
                     'KEY 3\nFILE "A"\nMATCH "*.A'):
            self.assertTrue(core.parse_config(text)[1], text)

    def test_priority_and_order(self):
        a = core.parse_config('FILE "A"\nKEY 3\nPRIO 0\nMATCH "*"')[0]
        b = core.parse_config('file "b"\nkey 3\nmatch "*.b" "*,b"\nkey return\nmatch "*.b"')[0]
        self.assertEqual(core.compile_man_usr(core.order_entries([("b", b), ("a", a)])),
                         b"  1//PLUGINS/:\0B\0*.B\0=\0=\0B\0*.B\0B\0*,B\0A\0*\0=\0=\0\0")

    def test_hides(self):
        self.assertTrue(core.hides(b"*", b"*.SID"))
        self.assertTrue(core.hides(b"*", b"*,SID"))
        self.assertTrue(core.hides(b"*,PRG", b"X*,PRG"))
        self.assertFalse(core.hides(b"*,PRG", b"X*"))
        self.assertFalse(core.hides(b"*.SID", b"*,SID"))


class InFolder(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        os.mkdir(os.path.join(self.dir.name, "plugins"))

    def release(self, name, files):
        with zipfile.ZipFile(os.path.join(self.dir.name, "plugins", name), "w") as z:
            for f, data in files.items():
                z.writestr(f, data)

    def project(self):
        return core.Project(self.dir.name)


class Projects(InFolder):
    def test_build(self):
        self.release("HVSID_player_v5e.zip", {"sid v5e": PRG, "hvsid player.txt": b"doc"})
        self.release("vd64-plugin-0.03.zip", {"plugins/vd64,prg": DRV, "plugins/vd71,prg": DRV})
        self.release("vd64-plugin-0.18.zip", {
            "x/plugins/vd64": DRV, "x/plugins/registry/vd64,seq":
            b'KEY RETURN\rFILE "VD64"\rMATCH "*.D64" "*,D64"\r'})
        p = self.project()
        self.assertEqual([(r.id, p.is_enabled(r)) for r in p.releases],
                         [("sid", True), ("vd64", True), ("vd64", False)])  # the newest first
        out = os.path.join(self.dir.name, "out.zip")
        p.result().write_zip(out)
        with zipfile.ZipFile(out) as z:
            self.assertEqual(sorted(z.namelist()), [
                "man,usr", "plugins/docs/hvsid player,txt", "plugins/registry/sid,seq",
                "plugins/registry/vd64,seq", "plugins/sid,prg", "plugins/vd64,prg"])
            self.assertEqual(z.read("man,usr"), b"  1//PLUGINS/:\0VD64\0*.D64\0VD64\0*,D64\0=\0=\0"
                             b"SID\0*.SID\0SID\0*,SID\0=\0=\0\0")
            self.assertEqual(z.read("plugins/sid,prg"), PRG)
        # the older version replaces the newer one, with only its own drivers
        old = p.releases[2]
        self.assertEqual(p.enable(old, True), [p.releases[1]])
        self.assertNotIn('FILE "VDFI"', old.default_config)
        self.assertFalse(p.result().errors)

    def test_sidplay_leaves_key_2_to_the_unpackers(self):
        self.release("music.zip", {"plugins/sidplay": PRG, "plugins/registry/sidplay,seq":
                                   b'PRIO 2\rFILE "SIDPLAY"\rKEY 2\rMATCH "*.PRG" "*,PRG"\r'})
        self.release("Z64_plugin.zip", {"z64": PRG})
        by_key = self.project().result().by_key
        self.assertEqual(core.try_name(by_key, "1!game,prg")["2"].file, b"Z64")
        self.assertEqual(core.try_name(by_key, "tune,prg")["2"].file, b"SIDPLAY")

    def test_edit_and_restore(self):
        self.release("sid.zip", {"sid": PRG})
        p = self.project()
        r = p.releases[0]
        p.set_config(r, 'KEY 2\nFILE "SID"\nMATCH "*,SID"')
        again = self.project()
        self.assertTrue(again.is_edited(again.releases[0]))
        self.assertIn(b"=\0SID\0*,SID\0=\0=\0", again.result().man_usr)
        again.set_config(again.releases[0], r.default_config)
        self.assertEqual(os.listdir(p.config_dir), [])

    def test_errors_stop_the_zip(self):
        self.release("sid.zip", {"sid": PRG})
        p = self.project()
        out = os.path.join(self.dir.name, "out.zip")
        for text in ('KEY 3\nFILE "NOTHERE"\nMATCH "*"', "KEY 7", 'KEY 3\nFILE "SID"\n' + "".join(
                'MATCH "*.%030d"\n' % i for i in range(40))):
            p.set_config(p.releases[0], text)
            self.assertTrue(p.result().errors, text[:40])
            self.assertRaises(core.ConfigError, p.result().write_zip, out)
        self.assertFalse(os.path.exists(out))

    def test_bad_zips(self):
        with open(os.path.join(self.dir.name, "plugins", "broken.zip"), "wb") as f:
            f.write(b"not a zip")
        self.release("tool.zip", {"tool.prg": b"\x01\x08" + bytes(40)})
        self.assertEqual([name for name, _ in self.project().bad], ["broken.zip", "tool.zip"])

    def test_unknown_plugin_gets_a_template(self):
        self.release("new-v1.zip", {"plugins/new,prg": PRG})
        p = self.project()
        self.assertFalse(p.is_enabled(p.releases[0]))
        text = p.releases[0].default_config
        entries, problems = core.parse_config(
            "\n".join(l.lstrip(";") for l in text.splitlines() if l.startswith((";FILE", ";KEY", ";MATCH"))))
        self.assertEqual((len(entries), problems), (2, []))


class FunctionKeys(InFolder):
    def program(self, *lines):
        return b"\x01\x08" + b"".join(b"\x01\x08" + n.to_bytes(2, "little") + text + b"\0"
                                     for n, text in lines) + b"\0\0"

    def test_round_trip(self):
        for keys in (fk.DEFAULTS, [("", False)] * 8,
                     [('L{cf}":*",8:?"A;B,C+D"', True), ('{01}"_{ff}', False)] + [("", True)] * 6):
            self.assertEqual(fk.read_boot(fk.make_boot(keys)), (list(keys), []))

    def test_def_order_and_links(self):
        boot = fk.make_boot([("K%d" % n, False) for n in range(1, 9)])
        self.assertIn(b"\x96F1$,F3$,F5$,F7$,F2$,F4$,F6$,F8$\0", boot)
        self.assertEqual(boot[:2], b"\x01\x08")
        at = 0x0801
        while boot[at - 0x07FF + 1]:  # the links must lead to the end
            at = int.from_bytes(boot[at - 0x07FF:at - 0x07FF + 2], "little")
        self.assertEqual(at - 0x07FF + 2, len(boot))

    def test_limit(self):
        self.assertEqual(fk.problems([("A" * 15, False)] * 8), ([], []))
        self.assertIn("1 characters too long", fk.problems([("A" * 15, True)] + [("A" * 15, False)] * 7)[0][0])

    def test_long_lines_are_split(self):
        keys = [("{93}" * 120, False)] + [("", False)] * 7
        boot = fk.make_boot(keys)
        self.assertLess(max(len(text) for _, text in fk._lines(boot)), 250)
        self.assertEqual(fk.read_boot(boot)[0], keys)

    def test_return_in_the_text(self):
        self.assertIn("F2: a RETURN", fk.problems([("", False), ("A{0d}B", True)] + [("", False)] * 6)[0][0])

    def test_reads_other_programs(self):
        boot = self.program((0, b"A$\xb2\xc7(13):Q$\xb2\xc7($22)"), (5, b"\x97 53280,0"),
                            (6, b'\x96 Q$\xaa"X:,"\xaaQ$\xaaA$,"3","5"\xaaA$\xaa"Z","7","2","4","6",N$'))
        keys, notes = fk.read_boot(boot)
        self.assertEqual(keys, [('"X:,"', True), ("2", False), ("3", False), ("4", False), ("5", True),
                                ("6", False), ("7", False), ("", False)])
        self.assertIn("in line 5.", notes[0])
        self.assertIn("F5 had text after", notes[1])

    def test_refuses_what_it_cant_read(self):
        for data in (b"", b"\x01\x08", b"no program at all", self.program((1, b"\xa2")),
                     self.program((1, b'\x96"1","2"')), self.program((1, b"\x96" + b",".join([b"\xc4(1)"] * 8)))):
            with self.assertRaises(core.ConfigError):
                fk.read_boot(data)

    def test_in_the_zip_only_when_asked(self):
        self.release("sid.zip", {"sid": PRG, "registry/sid,seq": b'KEY 3\rFILE "SID"\rMATCH "*.SID"\r'})
        p = self.project()
        self.assertNotIn("boot,prg", p.result().files())
        p.keys, p.boot_in_zip = [("LIST", True)] + p.keys[1:], True
        p.save_settings()
        p = self.project()
        self.assertEqual(fk.read_boot(p.result().files()["boot,prg"])[0], p.keys)
        self.assertEqual(p.keys[0], ("LIST", True))
        p.keys[0] = ("A" * 200, True)
        self.assertTrue(p.result().errors)


class Updates(InFolder):
    """A new version in the plugins folder; vd64 has its own registry file here."""

    def vd64(self, version, *drivers):
        text = "KEY RETURN\r" + "".join('FILE "%s"\rMATCH "*,%s"\r' % (d, d[1:]) for d in drivers)
        files = {"plugins/" + d.lower(): DRV for d in drivers}
        files["plugins/registry/vd64,seq"] = text.encode()
        self.release("vd64-plugin-%s.zip" % version, files)

    def ticked(self, p):
        return [r.zip_name for r in p.releases if p.is_enabled(r)]

    def start(self, *versions):
        for v in versions:
            self.vd64(v, "VD64")
        p = self.project()
        p.save_settings()
        return p

    def test_new_version_with_edited_config(self):
        p = self.start("0.18")
        p.set_config(p.releases[0], 'KEY 2\nFILE "VD64"\nMATCH "*,D64"')
        self.vd64("0.19", "VD64", "VP00")
        p = self.project()
        self.assertEqual(self.ticked(p), ["vd64-plugin-0.19.zip"])
        text = p.config(p.releases[0])
        self.assertIn('KEY 2\nFILE "VD64"', text)
        self.assertIn(';FILE "VP00"\n;KEY RETURN\n;MATCH "*,P00"', text)
        self.assertFalse(p.result().errors)
        self.assertIn("with your config", p.news[0])

    def test_two_new_versions(self):
        self.start("0.18")
        self.vd64("0.19", "VD64")
        self.vd64("0.20", "VD64")
        self.assertEqual(self.ticked(self.project()), ["vd64-plugin-0.20.zip"])

    def test_chosen_versions_stay(self):
        p = self.start("0.17", "0.18")
        p.enable(p.releases[1], True)
        self.vd64("0.19", "VD64")
        self.assertEqual(self.ticked(self.project()), ["vd64-plugin-0.17.zip"])

    def test_idedos_090_version_stays(self):
        self.start("0.03")
        self.vd64("0.19", "VD64")
        self.assertEqual(self.ticked(self.project()), ["vd64-plugin-0.03.zip"])

    def test_unticked_plugin_stays_unticked(self):
        p = self.start("0.18")
        p.enable(p.releases[0], False)
        self.vd64("0.19", "VD64")
        self.assertEqual(self.ticked(self.project()), [])

    def test_too_big_version_does_not_replace(self):
        self.start("0.18")
        self.release("vd64-plugin-0.19.zip", {"vd64": DRV, "registry/vd64,seq": b'KEY 2\rFILE "VD64"\r'
                                              + b'MATCH "*.234567890123456789012345678"\r' * 40})
        p = self.project()
        self.assertEqual(self.ticked(p), ["vd64-plugin-0.18.zip"])
        self.assertIn("doesn't fit", p.news[0])

    def test_states(self):
        p = self.start("0.18")
        path = os.path.join(p.plugins_dir, "vd64-plugin-0.18.zip")
        os.utime(path, (1735732800, 1735732800))  # 2025-01-01
        self.release("ARK_plugin.zip", {"ark": PRG})
        p.site_dates["ARK_plugin.zip"] = "2003-08-31 21:22"
        found = []
        for name, date in (("vd64-plugin-0.18", "2025-03-12 18:50"), ("vd64-plugin-0.19", ""),
                           ("vd64-plugin-0.03", ""), ("ark-plugin-v2", ""), ("sid", ""),
                           ("ARK_plugin", "2003-08-31 21:22")):
            found.append(core.Download("https://x/%s.zip" % name, "", ""))
            found[-1].date = date
        self.assertEqual(list(core.download_states(found, p).values()),
                         [core.CHANGED, core.UPDATE, core.OLDER, core.UPDATE, core.NEW, core.HERE])

    def test_changed_file_keeps_the_old_one(self):
        p = self.start("0.18")
        path = os.path.join(p.plugins_dir, "vd64-plugin-0.18.zip")
        with open(path, "rb") as f:
            old = f.read()
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as z:
            z.writestr("vd64", DRV)
        real, core._get = core._get, lambda url: data.getvalue()
        try:
            core.fetch(core.Download("https://x/vd64-plugin-0.18.zip", "", ""), p.plugins_dir)
        finally:
            core._get = real
        with open(os.path.join(p.plugins_dir, "old", "vd64-plugin-0.18.zip"), "rb") as f:
            self.assertEqual(f.read(), old)
        self.assertEqual(self.ticked(self.project()), ["vd64-plugin-0.18.zip"])


class Downloads(unittest.TestCase):
    def test_dates(self):
        self.assertEqual(core.parse_dates('<a href="a-v2.zip">a-v2.zip</a>    2009-06-14 21:27  2.0K'),
                         {"a-v2.zip": "2009-06-14 21:27"})

    def test_families(self):
        for a, b in (("HVSID_player_v5e.zip", "HVSID-player-v6.zip"), ("ARK_plugin.zip", "ark-plugin-v2.zip"),
                     ("id64-v0.7b.zip", "id64-v0.8.zip")):
            self.assertEqual(core.family_of(a), core.family_of(b))
        self.assertNotEqual(core.family_of("id64-v0.7b.zip"), core.family_of("vd64-plugin-0.18.zip"))

    def test_page(self):
        page = ('<tr><td id="a"><a href="site/Tools/Plugins/a-v2.zip" translate="no">A Plug&shy;in v2</a>'
                '<td><b>Views</b> A &amp; B<td>2 K<td>Me<tr><td><a href="site/Tools/Plugins/..%2Fx.zip">'
                'bad</a><td>x<td>1 K<a href="site/Tools/Music/b.zip">B</a><td>x<td>')
        found = core.parse_download_page(page)
        self.assertEqual([(d.zip_name, d.title, d.text) for d in found],
                         [("a-v2.zip", "A Plugin v2", "Views A & B")])
        self.assertEqual(found[0].url, "https://singularcrew.hu/ide64warez/site/Tools/Plugins/a-v2.zip")


if __name__ == "__main__":
    unittest.main()
