# cfs_fsck.py: check, repair and speed up IDE64 CFS disks

`cfs_fsck.py` works on an IDE64 CFS disk image (`.hdd`/`.img`, a copy of a CF
card). It needs Python 3.4 or later and `cfs_image.py` in the same folder.

    python cfs_fsck.py ide64.hdd              check (reads only)
    python cfs_fsck.py -l ide64.hdd           check, and show the layout: files in
                                              pieces, free space, and how far a
                                              save searches for space
    python cfs_fsck.py --repair ide64.hdd     repaired copy: ide64-repaired.hdd
    python cfs_fsck.py --optimize ide64.hdd   faster saving: ide64-optimized.hdd

`--repair` and `--optimize` write a copy beside the image (or to `-o NAME`);
the image itself is changed only with `--in-place`. `--optimize` works only on
a disk that checks clean, so repair it first if the check finds problems.

## Why saving gets slow, and what --optimize does

When IDEDOS saves, it looks for free space starting from the group of 4096
sectors that holds the folder, and goes on group by group. Each full group on
the way costs it a bitmap read, about 16 ms. On a disk filled from the start,
the folders sit in full groups and the free space is far behind them, so the
first save into a folder can take seconds.

`--optimize` keeps the last few hundred sectors of every group free. It moves
whole files from there into free space lower down. Folders and file entries
stay where they are, and every file reads exactly as before. A save then finds
free space in the folder's own group.

## Example: an 8 GB disk with 178,000 files

The disk has four partitions, filled with games, demos and the HVSC.
`--optimize` took 77 s, including copying the 8 GB. It moved 20,129 files
(857 MB).

Saves timed in VICE with IDEDOS 0.91:

| saving into | before | after |
|---|---|---|
| `GAMES_V13/M/MC/METALLIC LEGEND`, first save | 9.33 s | 0.15 s |
| the same folder, second save | 1.62 s | 0.15 s |
| `GAMES_V13/Z` after a CD, two saves | 1.75 s, 1.72 s | 0.37 s, 0.38 s |

A save to an empty disk takes about 0.2 s.

Full groups a save passes, from `cfs_fsck.py -l`. "Typical" is the median over
all folders; "worst" is the slowest folder.

| partition | before: typical / worst | after: typical / worst |
|---|---|---|
| 1 | 7 / 25 (0.1 s / 0.4 s) | 0 / 0 |
| 2 (HVSC) | 30 / 89 (0.5 s / 1.4 s) | 0 / 1 |
| 3 (games) | 588 / 844 (9.4 s / 13.5 s) | 0 / 0 |
| 4 (demos) | 345 / 930 (5.5 s / 14.9 s) | 0 / 0 |

Checks after optimizing: all 178,413 files compared byte for byte with the
original, and all the same. `cfs_fsck.py` found no problems. IDEDOS loaded 8
of the moved files (2 from each partition) correctly.

Some very large files may end up in pieces, where no free stretch is big
enough for them (7 files on this disk). They still read the same.

The copy needs as much free disk space as the image. Keep the original until
you have tried the optimized copy.
