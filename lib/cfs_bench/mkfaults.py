# SPDX-License-Identifier: GPL-2.0-or-later
"""One disk per planted fault, made by the fsck and repair tests' own planting
code: each test runs until it would check or repair, and its disk is saved instead.

    python -I mkfaults.py OUTDIR

For cross-checks with IDEDOS's CFSfsck (cfsfsck_vice.py): of the disks as
planted, and of the copies cfs_fsck.py --repair makes of them."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import test_cfs_image as T  # noqa: E402

OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)


class Planted(Exception):
    pass


FSCK = ["test_clean_disk", "test_cross_linked", "test_used_but_marked_free", "test_lost_sectors",
        "test_free_bit_past_the_partition", "test_folder_chain_loop",
        "test_address_outside_the_partition", "test_label_with_the_wrong_parent",
        "test_sectors_past_the_end_of_a_file", "test_unknown_entry_type",
        "test_closed_entry_of_type_0",
        "test_folder_reached_twice", "test_unclosed_file", "test_bad_character_in_a_name"]
# faults only the repair tests plant
REPAIR = ["test_tree_loop", "test_cross_linked_tree", "test_cross_linked_with_a_folder",
          "test_unknown_type_of_a_folder"]

for cls, names, step in ((T.Fsck, FSCK, "fsck"), (T.Repair, REPAIR, "repair")):
    for name in names:
        t = cls(name)
        t.setUp()

        def save(*_, name=name, t=t, **__):
            with open(os.path.join(OUT, name[5:] + ".hdd"), "wb") as f:
                f.write(t.disk)
            raise Planted()
        setattr(t, step, save)
        try:
            getattr(t, name)()
        except Planted:
            pass
        finally:
            t.tearDown()
        print(name[5:] + ".hdd")
