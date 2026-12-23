# Timing IDEDOS saves in VICE (CFS free-sector search)

How long IDEDOS takes to save, and where it puts new files, on disks laid out
on purpose. Used to find out what "optimizing" a CFS disk should do.

- `savebench.asm`: a C64 program that saves T1-T4 (2, 16, 2, 32 KB) to device 12,
  reads the jiffy clock around each save and saves the timings as RESULTS on the
  same disk. `-D CD_FIRST=1` sends `CD:SUB` first. Build:
  `64tass -C -o savebench.prg savebench.asm` (no `-a`: the names must stay PETSCII).
- `mkfull.py out.hdd FULL [SUBGROUP]`: a 128 MB disk with the first FULL groups of
  4096 sectors marked used, and optionally a folder SUB in group SUBGROUP.
- `where.py disk.hdd`: the timings from RESULTS and where each file went.
- `cdbench.asm`: saves and CDs in turn (root, root, CD:SUB, SUB, CD up, root,
  root), each timed, RESULTS in the root at the end. Build like savebench; the
  step table is easy to change for other paths (names as the disk has them:
  `$C1-$DA` for capitals typed in the lower-case set).

Run (headless VICE from the c64-tools skill, the IDEDOS 0.91 .crt from the
singularcrew.hu download page with "Download in .crt format"):

    printf 'l "savebench.prg" 0\ng 080d\n' > start.mon
    x64 -default -warp -soundwarpmode 0 -drive8type 0 -sounddev dummy \
        -cartcrt idedos.crt -IDE64image1 disk.hdd -initbreak ready \
        -moncommands start.mon -limitcycles 200000000
    python where.py disk.hdd

The monitor starts the program at READY: VICE's autostart types RUN through
the keyboard buffer, which doesn't work with IDEDOS.

What it showed (IDEDOS 0.91 beta 2026-10-11, 128 MB disk, 60 of 64 groups full):

| folder saved into | first save | where the files went |
|---|---|---|
| fresh disk (nothing full) | 0.20 s | group 0: tree nodes at 4-7, data from 128 |
| SUB in group 62 (free) | 0.17 s | group 62, right after the folder |
| SUB in group 30 | 0.65 s | group 60 |
| the root, group 0 | 1.15-1.20 s | group 60 |

So IDEDOS looks for free sectors from the group of the folder it saves into,
onwards, about 16 ms for each full bitmap sector it passes. That is the first
save after start (or after the CD); the next saves into the same folder cost
only 4-6 jiffies more than on a fresh disk. Tree nodes go in sectors 2-127 of a
group, data in 128-4095.

After a CD the long search comes back (`cdbench.asm`, the same disk, SUB in group 30):

| steps | seconds |
|---|---|
| root, root, CD:SUB, SUB, CD up, root, root | 1.20, 0.27, -, 0.22, -, 1.17, 0.25 |
| CD:SUB, SUB, SUB, CD up, root, CD:SUB, SUB | -, 0.65, 0.22, -, 1.17, -, 0.22 |

IDEDOS seems to remember only its last search, where it started and where it
found space: a save from a folder inside that stretch is quick, one from a
folder before it searches again.

On the 8 GB `ide64.img` (a copy), partition 3: the first save into
`GAMES_V13/M/MC/METALLIC LEGEND` took 9.33 s (`cfs_fsck.py -l` predicts 588
full bitmap sectors, 9.4 s), the second 1.62 s; after CDs to `GAMES_V13/Z` two
saves took 1.75 and 1.72 s. A fresh disk takes 0.2 s. A disk with its folders at the start and all free space at the
end (what a classic defragmenter makes) is the slowest to save to.

The same bench on the copy `cfs_fsck.py --optimize` made of it: the saves into
METALLIC LEGEND took 0.15 and 0.15 s, those into Z 0.37 and 0.38 s. Z's
folder is 15 sectors long (groups 507-511); the new entries went into its last
sector, in group 511, and their data into that group too: no full bitmap read.
Where a group's sectors 2-127 are full, IDEDOS puts the tree root in the data
area (sector 128 on), so that costs nothing either. cfs_fsck finds the copy
clean after these IDEDOS saves.

IDEDOS writes only to disks with a PC partition record (type $CF, from sector 1
to the end, 55 AA): without it it reads the disk but saves nothing.

The headless `x64.exe` of the c64-tools can't reach past 2 GB of an image: its
`off_t` is 32 bits, so sectors from 4,194,304 on are neither read nor written
(the saves still say SAVING). Disks bigger than that need the GTK x64sc
(`-default +saveres -warp ...`, the same options).

## What IDEDOS does when it writes

- `dosbench.asm`: saves A and B, scratches A, then fills a new folder BIG
  with 1-byte files until a save fails, and saves the count and the error
  message as RESULTS. On IDEDOS 0.91: scratch frees A's sectors (nothing in
  `%DELETED  FILES%`), and BIG stops at 64 sectors, 1023 files, with
  `72, PARTITION FULL`.
- `loadcheck.asm`: loads PCFILE and PCDIR/PCIN (written by the PC with
  cfs_image.py) to their own addresses and stops; the PC compares the RAM
  (monitor `bank ram` first: the cartridge ROM shows at $8000-$9FFF).
- `pcsave.asm` (`-D DEVICE=n`, the PCLink device; 13 in VICE's default
  setup): over PCLink, CD into GAMES.HDD, SAVE, MD, SAVE in it, S:FILE01.
  VICE with `-IDE64USB -IDE64USBAddress ip4://127.0.0.1:PORT` and the PC
  Drive server's PCLink to 127.0.0.1:PORT, with writes into images on.

## Cross-checking cfs_fsck.py with IDEDOS's CFSfsck

`mkfaults.py OUTDIR` writes one disk per planted fault of the fsck and repair
tests (and the clean one). To check repairs, repair each into a copy
(`cfs_fsck.py --repair -o FIXED.hdd FAULT.hdd`) and run CFSfsck on the copy:
it should find nothing to ask about, no lost and no new sectors.

`cfsfsck_vice.py auto DISK LOG` runs CFSfsck 0.08b (from the IDEDOS
utilities zip) on a disk in VICE: drive 0, partition 1, every question
answered I)gnore, the screen text logged. It needs an x64sc with
the monitor's `keymatrix` command and the paths in `VICE`, `IDEDOS_CRT` and
`CFSFSCK`; `PREFER=T` answers T)runcate where offered (I)gnore on a looping
folder walks the loop for ever). Run it on copies only: CFSfsck repairs the
disk as it goes (frees lost sectors, removes unclosed files).

`mkfaults.py` makes the disks with one planted fault each that it was run on.
