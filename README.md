# PC Drive: folders on a PC for the IDE64 and the Ultimates

> **Ultimates have no official support for this at the moment.** The `/pc` part
> needs PC Drive in the Ultimate's own firmware, and no official firmware
> release has it. It is a proposal by the author of this project, who isn't
> speaking for the makers of the Ultimate. The IDE64 part (PCLink) works today
> and doesn't need it.

One program serves folders on a PC in two ways:

- to IDE64 IDEDOS over PCLink, in place of ideservd;
- to Ultimate 1541-II+/Ultimate 64 machines as `/pc`, with firmware that has
  PC Drive (see the note above). `PROTOCOL.md` describes what the two say to
  each other.

Start it by double-clicking `pcdrive.pyw`. It needs Python 3.8 or newer;
`manual.html` tells the rest (download it and open it in a browser).
`CHANGELOG.md` lists what has changed. Without the window, run
`lib/pcdrive_server.py --help`.

Nothing else needs installing: it uses only Python's standard library. Some
Linux systems have the window toolkit in its own package
(`sudo apt install python3-tk`).

## IDE64 ImageTool: files in and out of an IDE64 disk image

`ide64imagetool.pyw` is a second program: a window with the PC's files on the left and
an IDE64 disk image (`ide64.hdd`, CFS 0.11) on the right. It copies files and
whole folders both ways, can make folders and delete on the disk, and makes new
disks. It can
also download the games and applications of the IDE64 Warez site
(https://singularcrew.hu/ide64warez/) straight onto the disk, and set up the
plugins and function keys of the IDE64 file manager. Nothing
needs to be serving. Don't use it to change an image that VICE or PC Drive has
open. `manual.html`, chapter 8, tells the rest. `make_imagetool.py` makes a zip
of it without the rest of PC Drive.

## Compared with ideservd

What stays the same:

- The PCLink protocol: both command sets, with and without CRC. The PCLink
  part is a translation of ideservd 0.35i. A scripted 180-step session got
  the same answers, byte for byte, from this program and from the Windows
  and Linux builds of ideservd. The only differences are the things listed
  as better below.
- The links: network (`-m vice`: an Ultimate with the IDE64 core, or VICE),
  the USB cable of an IDE64 cartridge, and Ethernet with an RR-Net or ETH64
  (`-m eth`).
- How PC names show to IDEDOS (dot, comma or whole name, as in ideservd).

What is better:

- **Disk images as folders** (an option): `.d64`, `.d71` and `.d81` can be
  CD'd into and loaded from, read-only. IDE64 `.hdd` disk files open the same
  way, and IDEDOS can also save into them with a second option. ideservd
  shows these as plain files.
- **Several links at once from one window**, network, USB and Ethernet,
  each with its own tickbox. The same folders are also served to Ultimates
  as `/pc` at the same time.
- **Names typed in capitals** (on the C64's upper-case screen) find PC files
  and folders with small letters: `CD:GAMES` finds `Games`. ideservd never
  matched those, on Windows or Linux.
- **The listing header shows the folder's name**, where ideservd leaves it
  blank.
- **Writing allowed per shared folder.** A read-only folder answers
  `26, WRITE PROTECT ON`.
- **It stays inside the shared folders.** Every path is checked, links and
  junctions that lead out are hidden (unless allowed in Options), and Windows
  device names like CON and NUL can't be made. ideservd doesn't check these.
- **IDEDOS's own commands**: rename and move (`R`), lock (`L`), hide
  (`EH`), write protect (`W-0`/`W-1`), the clock (`T-RA`), partition info
  (`G-P`), and inside `.hdd` disks also folder headers (`R-H`), change root
  (`CR`) and links. ideservd answers these `31, UNKNOWN COMMAND`.
- **Append (`,A`) appends on Windows too**, as it does on Linux.
- **The log shows what happens**: loads, saves, listings, CD, MD, RD and
  scratches, with the size, time and speed of each load and save. "Log every
  request" shows the protocol detail.
- **Windows, Linux and macOS from the same files**, with nothing to compile
  or install but Python. Settings are saved as they are changed.
- **CFS disk tools** come with it: `lib/cfs_fsck.py` checks, repairs and
  speeds up IDE64 CFS disks. See `lib/cfs_fsck_README.md`.

What it doesn't do (ideservd does):

- ideservd's other cables: parallel, X1541, PC64 and RS-232.

What neither does: relative files (REL), which IDEDOS has on its own disks. Over
PCLink IDEDOS doesn't send the `P` (record) command or ask for the records, so
no PC program can serve them.

The USB cable of a real IDE64 cartridge works on Windows and on Linux. Not
tried on real hardware yet: a C64 with an RR-Net (tested against ideservd
with a Linux PC playing the C64), and USB on macOS.

## USB on Linux

A normal user needs access to the IDE64's USB device. As root, put this in
`/etc/udev/rules.d/60-ide64-usb.rules`:

    SUBSYSTEM=="usb", ATTRS{idVendor}=="0403", ATTRS{idProduct}=="6001", MODE="0666"
    SUBSYSTEM=="tty", ATTRS{idVendor}=="0403", ATTRS{idProduct}=="6001", MODE="0666"

then run `udevadm control --reload` and plug the cable in again.

## Safety

A shared folder is read-only until you make it writable. The connection isn't
encrypted, and the password travels as plain text: use it on your own network,
not over the internet.

## Tests

Run any `lib/test_*.py` with Python. `test_pclink.py` also compares this program
with ideservd, byte for byte, when `PCLINK_IDESERVD` names an ideservd program.

## Licence and credits

Copyright (C) 2026 grue74. Free software under the GNU General Public License,
version 2 or (at your option) any later version; see `LICENSE`. It comes with
no warranty.

`lib/pclink.py`, `lib/pclink_eth.py` and `lib/pclink_usb.py` are translated from
**ideservd** 0.35i, part of IDEDOS, by Kajtar Zsolt (Soci/Singular), with the
Win32 port by Josef Soucek, serial support by Borsanyi Attila and serial fixes
by Silver Dream. Parts of `lib/cfs_image.py` are
translated from **fusecfs** 2.0.4, Kajtar Zsolt's CFS 0.11 FUSE driver.
All of these are under the same licence.

Written with Claude Code.
