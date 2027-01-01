#!/usr/bin/python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Makes the release of IDE64 ImageTool without the rest of PC Drive:

    python make_imagetool.py FOLDER

writes FOLDER/ide64imagetool.zip and FOLDER/imagetooldoc/ (index.html and its
screenshots, for a web server, beside the zip; the zip has the same). The manual is chapter 8 of
manual.html, so there is one text to keep up to date."""

import os
import re
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
MODULES = ("cbm_image", "cfs_fsck", "cfs_image", "functionkeys", "hdd_check", "hdd_copy", "hdd_gui",
           "hdd_new", "hdd_plugins", "hostattrs", "ide64warez", "keysgui", "pcdrive_gui", "pcdrive_server",
           "pclink", "plugincore", "plugingui", "warez_gui")
TOP = "ide64imagetool/"

README = """# IDE64 ImageTool

Copies files between a PC and an IDE64 disk image (`ide64.hdd`, CFS 0.11),
makes new disks, checks and repairs the disk, and downloads the games and applications of the
IDE64 Warez site (https://singularcrew.hu/ide64warez/) straight onto it. It also
sets up the plugins and function keys of the IDE64 file manager.

Unpack the zip and double-click `ide64imagetool.pyw`. It needs Python 3.8 or
newer and nothing else. On Linux and macOS start it with
`python3 ide64imagetool.pyw`; some Linux systems have the window toolkit in its
own package (`sudo apt install python3-tk`).

The manual is `imagetooldoc/index.html`. `lib/cfs_fsck_README.md` tells about
the disk check on the command line.

Keep a copy of a disk you care about, and don't change an image that is open in
VICE or another program.

## Licence and credits

Copyright (C) 2026 grue74. Free software under the GNU General Public License,
version 2 or (at your option) any later version; see `LICENSE`. It comes with
no warranty.

It shares its code with PC Drive. `lib/pclink.py` is translated from
**ideservd** 0.35i, part of IDEDOS, by Kajtar Zsolt (Soci/Singular), with the
Win32 port by Josef Soucek, serial support by Borsanyi Attila and serial fixes
by Silver Dream. Parts of `lib/cfs_image.py` are translated from **fusecfs**
2.0.4, Kajtar Zsolt's CFS 0.11 FUSE driver. All of these are under the same
licence.

Written with Claude Code.
"""

START = """<h1>IDE64 ImageTool</h1>
<p>Copies files between your PC and an IDE64 disk image (<code>ide64.hdd</code>, CFS 0.11), makes
new disks, checks and repairs them, and downloads games and applications straight onto it. They come from the
IDE64 Warez site, <a href="https://singularcrew.hu/ide64warez/">https://singularcrew.hu/ide64warez/</a>,
where the releases and their makers are listed. It also sets up the plugins and function keys of
the IDE64 file manager.</p>

<h2>Starting it</h2>
<p>Unpack <code>ide64imagetool.zip</code>. It needs <a href="https://www.python.org/downloads/">Python</a>
3.8 or newer, and nothing else.</p>
<ul>
  <li><b>Windows:</b> double-click <code>ide64imagetool.pyw</code>, or drop a disk image on it.</li>
  <li><b>Linux and macOS:</b> <code>python3 ide64imagetool.pyw</code>. Some Linux systems have the
      window toolkit in its own package: <code>sudo apt install python3-tk</code>.</li>
</ul>

<h2>Copying files</h2>
"""


def read(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as f:  # any line ends become \n
        return f.read()


def once(text, old, new):
    if text.count(old) != 1:
        raise SystemExit("manual.html has changed: %r is there %d times" % (old, text.count(old)))
    return text.replace(old, new)


def manual():
    """(the page, the names of its pictures)"""
    page = read("manual.html")
    head = once(page[:page.index("<body>")], "PC Drive manual", "IDE64 ImageTool manual")
    title = "<h2>8. IDE64 ImageTool: work with IDE64 disk images</h2>\n"
    body = page[page.index(title) + len(title):]
    body = once(body, "<h3>", "<h2>") if body.count("<h3>") == 1 else body.replace("<h3>", "<h2>")
    body = body.replace("</h3>", "</h2>")
    body = once(body, "(chapter 7), which also has\n<code>--optimize</code>",
                "on the command line, which can also\nmake saving on the C64 faster "
                "(<code>--optimize</code>, see <code>lib/cfs_fsck_README.md</code>)")
    body = once(body, "as in PC Drive. The", "as on the C64. The")
    pictures = re.findall(r'src="manual/([^"]+)"', body)
    body = body.replace('src="manual/', 'src="')
    if re.search(r"chapter \d", body):
        raise SystemExit("the ImageTool chapter points to another chapter")
    return head + "<body>\n\n" + START + body, pictures


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    out = sys.argv[1]
    page, pictures = manual()
    files = {"README.md": README, "LICENSE": read("LICENSE"),
             "ide64imagetool.pyw": read("ide64imagetool.pyw"),
             "lib/cfs_fsck_README.md": read("lib/cfs_fsck_README.md"),
             "lib/ide64-plugins.md": read("lib/ide64-plugins.md"),
             "imagetooldoc/index.html": page}
    for name in MODULES:
        files["lib/%s.py" % name] = read("lib/%s.py" % name)
    for name in os.listdir(os.path.join(HERE, "lib", "defaults")):
        files["lib/defaults/" + name] = read("lib/defaults/" + name)
    files = {name: text.encode("utf-8") for name, text in files.items()}
    for name in os.listdir(os.path.join(HERE, "lib", "bundled")):
        with open(os.path.join(HERE, "lib", "bundled", name), "rb") as f:
            files["lib/bundled/" + name] = f.read()
    for name in pictures:
        with open(os.path.join(HERE, "manual", name), "rb") as f:
            files["imagetooldoc/" + name] = f.read()
    os.makedirs(os.path.join(out, "imagetooldoc"), exist_ok=True)
    with zipfile.ZipFile(os.path.join(out, "ide64imagetool.zip"), "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(files):
            z.writestr(TOP + name, files[name])
            if name.startswith("imagetooldoc/"):
                data = files[name]
                if name.endswith(".html"):  # beside the zip on a web server
                    zipped = "<code>ide64imagetool.zip</code>"
                    data = once(page, zipped, '<a href="../ide64imagetool.zip">%s</a>'
                                % zipped).encode("utf-8")
                with open(os.path.join(out, name), "wb") as f:
                    f.write(data)
    print("%d files in %s" % (len(files), os.path.join(out, "ide64imagetool.zip")))


if __name__ == "__main__":
    main()
