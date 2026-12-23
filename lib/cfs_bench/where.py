# SPDX-License-Identifier: GPL-2.0-or-later
"""After a savebench run: the timings from RESULTS and where IDEDOS put each new file.

    python -I where.py image.hdd
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import cfs_image  # noqa: E402

image = cfs_image.Image(sys.argv[1])
part = image.partitions[0]
root = cfs_image.Folder(image, part, part.root)
entries = {e.name: e for e in root.all_entries()}
if b"RESULTS" not in entries and b"SUB" in entries:  # the bench did CD:SUB
    root = root.child(entries[b"SUB"].index)
    entries = {e.name: e for e in root.all_entries()}
res = root.open(entries[b"RESULTS"].index).read_all()[2:]  # past the load address
print("folder sectors of the root:", [n for n, _ in root._sectors()])
for k, name in enumerate((b"T1", b"T2", b"T3", b"T4")):
    rec = res[k * 7:(k + 1) * 7]
    before = int.from_bytes(rec[0:3], "big")
    after = int.from_bytes(rec[3:6], "big")
    e = entries.get(name)
    where = ""
    if e is not None:
        f = root.open(e.index)
        sectors = [f.where(i) for i in range((e.size + 511) // 512)]
        group = lambda n: ((n - part.start) // 4096, (n - part.start) % 4096)
        where = "tree %d %s, data %d %s .. %d %s" % (f.root, group(f.root), sectors[0], group(sectors[0]),
                                                     sectors[-1], group(sectors[-1]))
    print("%s: %3d jiffies (%.2f s), failed=%d  %s" % (name.decode(), after - before,
                                                       (after - before) / 60, rec[6], where))
