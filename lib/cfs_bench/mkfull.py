# SPDX-License-Identifier: GPL-2.0-or-later
"""Test disks for IDEDOS's free-sector search: a freshly formatted 128 MB disk, and
the same with the first FULL groups of 4096 sectors marked used (bitmap only,
no files: IDEDOS doesn't check, the fsck would call them lost).

    python -I mkfull.py out.hdd FULL [SUBGROUP]

With SUBGROUP, a folder SUB whose sector is at position 10 of that group (in
group 0, 2 and 3 are the deleted files folder and the root).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import cfs_image  # noqa: E402
import test_cfs_image as T  # noqa: E402

out, full = sys.argv[1], int(sys.argv[2])
sub_group = int(sys.argv[3]) if len(sys.argv) > 3 else None
total = 262144  # 128 MB
start, end = 128, total - 1
b = T.CfsBuilder(total)
root, deleted = b.add_partition(b"", start, end)
b.directory(deleted, b"%DELETED  FILES%", deleted, root, [], made_by_format="deleted")
entries = [b.entry(b"%DELETED  FILES%", cfs_image.FTYPE_DIR, b"DIR", pointer=deleted,
                   hidden=True, locked=True, when=None)]
if sub_group is not None:
    g = start + sub_group * 4096
    sub = g + 10
    b._mark(g, 10 - 2, used=True)  # position 10 of the group
    b.directory(sub, b"SUB", sub, root, [])
    entries.append(b.entry(b"SUB", cfs_image.FTYPE_DIR, b"DIR", pointer=sub))
b.directory(root, b" " * 16, root, root, entries, made_by_format="root")
for k in range(full):
    g = start + k * 4096
    b.sector(g)[:] = bytes(512)  # every sector of the group used
b.save(out)
print(out, "groups full:", full)
