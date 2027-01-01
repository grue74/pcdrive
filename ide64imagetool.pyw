#!/usr/bin/python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""IDE64 ImageTool: copy files between this PC and an IDE64 disk image (ide64.hdd).

Double-click this file to open the window, or drop a .hdd file on it. On Linux
and macOS start it with `python3 ide64imagetool.pyw`. The program is in lib/: hdd_gui.py
is the window, hdd_copy.py does the copying. Needs Python 3.8 or newer with
tkinter.
"""

import os
import sys
import traceback

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))

import hdd_gui  # noqa: E402  (exits with a message when tkinter is missing)


def main():
    try:
        return hdd_gui.main()
    except Exception:
        # pythonw has no console: say it in a box
        text = traceback.format_exc()
        if sys.stderr is not None:
            sys.stderr.write(text)
        root = hdd_gui.tk.Tk()
        root.withdraw()
        hdd_gui.messagebox.showerror(hdd_gui.APP_NAME, "IDE64 ImageTool could not start:\n\n" + text)
        root.destroy()
        return 1


if __name__ == "__main__":
    sys.exit(main())
