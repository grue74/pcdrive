# PC Drive: what has changed

Newest first. "PCLink" is the IDE64 side and "Ultimate" the /pc side. How to
use it is in manual.html.

## 2026-12-31

- New: **IDE64 ImageTool** (`ide64imagetool.pyw`), a window that copies files and folders
  between the PC and an IDE64 disk image (`.hdd`), both ways, keeping their
  dates. It also makes folders and deletes on the disk, and splits folders of
  more than 510 entries, the most IDE64 Manager shows. For the HVSC it can put
  the song lengths into the SID files (a tickbox). See manual.html, chapter 8.
- IDE64 ImageTool: **Get IDE64 software** downloads games and applications from the
  IDE64 Warez site
  (singularcrew.hu/ide64warez) and puts each in a folder of its own on the
  disk, with the exact names their loaders ask for. When a partition's root is
  open it asks first, and offers the folders `IDE64 WAREZ` and `IDE64 APPZ`.
  It marks what is new on the site since last time.
- IDE64 ImageTool: **New disk** makes an empty disk image in a choice of sizes,
  with one to four partitions, and estimates how much room the games, the
  applications and HVSC take.
- IDE64 ImageTool: **File manager plugins** makes the config for the plugins of
  the IDE64 file manager and puts both on the disk; it also sets the function
  keys. It saves what it replaces first. This was the separate IDE64 plugin tool.
- IDE64 ImageTool: **Check disk** finds problems of an IDE64 disk, shows them in
  a log window with what a repair would do, and repairs the disk or a copy.

## 2026-12-23

- The window shows better which shared folders can be written to: a tickbox
  in the Writable column, and a button that says "Allow writing" or "Make
  read-only". Both now work while serving; the machines are disconnected for
  a moment.

## 2026-12-22

- Ultimate: one PC, set in the configuration menu under **PC Drive
  Settings** (PC Host, as `address` or `address:port`, and Password);
  `/pc` shows its shared folders straight away. This replaces the list of hosts with New Host, Edit and
  Remove, so set the PC again after updating the firmware. The firmware
  side is about 4.7 KB smaller for it. Needs a firmware built from this
  version.
- PCLink: IDEDOS's own commands, which ideservd answers with `31, UNKNOWN
  COMMAND`. Inside `.hdd` disks they work as on the IDE64's own disk (checked
  step by step against IDEDOS 0.91 in VICE):
  - `R` renames, moves between folders and changes a file's type;
  - `L` locks, `EH` hides, `R-H` sets a folder's header, `CR` changes root;
  - links: loading or CD'ing into a link follows it, `,J,W` writes one and
    `,J` reads it;
  - saving over a locked file answers `26, WRITE PROTECT ON`, as IDEDOS does.
  On the PC's folders: `R`, and `L`/`EH` set the PC's read-only and hidden
  flags (the same ones the Ultimate side uses). Nothing changes inside a
  read-only (locked) folder. A read-only file isn't scratched on Linux and
  macOS either, and dot files list as hidden. Everywhere: `W-0`/`W-1`
  write protect, `T-RA`/`T-RB`/`T-RD` the PC's clock, `G-P` partition info.
- PCLink: `S:A,B` scratches both names, as IDEDOS does.
- Relative files (REL) don't work over PCLink, and can't from the PC: IDEDOS
  (0.91 and the 2026-10-11 beta) answers the `P` (record) command itself and
  never asks the PC for the records.
- Tested: the USB cable of an IDE64 cartridge works on Linux too.
- The log shows the speed of each load and save when the file is closed, for
  example `loaded games/x.prg: 34,567 bytes in 1.25 s, 27.0 KB/s`. The time
  runs on the PC from the open to the close, so it is good for comparing
  links and settings. The Ultimate side's "closed" lines get the time and
  speed too.
- `lib/cfs_fsck.py --optimize` makes saving into an IDE64 CFS disk (.hdd,
  .img, a CF card copy) fast. It writes an optimized copy and leaves the
  original alone. On an 8 GB disk, the first save into a games folder went
  from 9.33 s to 0.15 s. See `lib/cfs_fsck_README.md`.
- The manual has fresh screenshots and prints cleanly; it is also on the
  share as `pcdrive-manual.pdf`.

## 2026-12-21

PCLink (IDE64):

- First version. It serves folders on the PC to IDEDOS like ideservd 0.35i,
  which it is translated from, and gives the same answers.
- Three kinds of link:
  - network: an Ultimate with the IDE64 core, or VICE;
  - the USB cable of an IDE64 cartridge (FTDI driver on Windows; libftdi or
    the kernel's /dev/ttyUSB on Linux);
  - Ethernet: a C64 with an RR-Net or ETH64, like `ideservd -m eth`.
- .d64, .d71 and .d81 files can show as folders: CD into them, LOAD from
  them, read-only. This is an option, off by default. Files past track 35 on
  40- and 42-track .d64s read right.
- IDE64 .hdd disk files (CFS) show as folders too, with the same option.
  IDEDOS can also save, scratch and make folders in them, in writable shares,
  with a second option.
- A name typed in capitals finds a PC file or folder with small letters when
  nothing matches exactly (CD:GAMES finds Games).
- A folder's listing shows the folder's name in its header.
- A USB cable another program holds says so in the window, instead of "no
  usable USB device".

The window:

- One window serves Ultimates and IDE64s at once, from the same shared
  folders, with a log for each side.
- Start it by double-clicking `pcdrive.pyw`. No console window opens, and
  errors go to `pcdrive.log`.
- Each link (network, USB, Ethernet) has its own tickbox. Every setting is
  saved as soon as it is changed.
- Writing is allowed or not for each shared folder (the Writable column).
- An Options page sets the listen address, whether links out of the shared
  folders are followed, how PC names show to IDEDOS, and the log level and
  length.
- Settings saved by a Microsoft Store Python are found.
- A short manual with screenshots: `manual.html`.

Ultimate (/pc, needs an Ultimate firmware with PC Drive):

- PC folders show on the Ultimate as `/pc`, over TCP port 6510. The Ultimate
  finds the PC on the network by itself.
- SoftIEC works on /pc files as on a USB stick.
- On Windows, starting a second server on a port that is already in use is
  an error. It used to start silently beside the first.
- When a listen address is set, Ultimates still find the PC.

CFS tools (`lib/cfs_fsck.py`, `lib/cfs_image.py`):

- `cfs_fsck.py` checks an IDE64 CFS disk and only reads it. Its findings
  were cross-checked with IDEDOS's own CFSfsck 0.08b.
- `--repair` writes a repaired copy.
- `-l` shows the layout: files in pieces, free space, and how long a save
  into each folder searches for free space.
- They run on Python 3.4 and up, so they work on Windows XP.
- They read a copy of a card's CFS partition that has no boot sector.
