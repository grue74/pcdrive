#!/usr/bin/python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""PC Drive: share folders on this computer with Ultimates and IDE64s.

Double-click this file to open the PC Drive window. On Windows a .pyw file runs
with pythonw, without a console window; on Linux and macOS start it with
`python3 pcdrive.pyw` (or make it executable). It takes the window's options:

    pcdrive.pyw                  open the window
    pcdrive.pyw --start          open it and start serving
    pcdrive.pyw --settings FILE  keep the settings in FILE

The program itself is in lib/: pcdrive_gui.py is the window, pcdrive_server.py
the server for the command line, cfs_fsck.py and cfs_image.py check and list
IDE64 disks (CFS). Needs Python 3.8 or newer with tkinter.
"""

import argparse
import os
import sys
import traceback

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))

import pcdrive_gui  # noqa: E402  (exits with a message when tkinter is missing)


def settings_path():
    """The settings file the window will use: --settings, or the default."""
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--settings", default=pcdrive_gui.default_settings_path())
    try:
        return ap.parse_known_args()[0].settings
    except SystemExit:  # --settings without a file: the window's own parser says so
        return pcdrive_gui.default_settings_path()


def log_to_file():
    """Without a console (pythonw) there is no stdout or stderr: print() does
    nothing and tracebacks are lost. Send both to pcdrive.log beside the
    settings file instead; returns its path, or None with a console."""
    if sys.stdout is not None and sys.stderr is not None:
        return None
    folder = os.path.dirname(os.path.abspath(settings_path()))
    path = os.path.join(folder, "pcdrive.log")
    try:
        os.makedirs(folder, exist_ok=True)
        log = open(path, "w", encoding="utf-8", buffering=1)
    except OSError:
        return None
    sys.stdout = sys.stderr = log
    return path


def show_error(text, log):
    """A message box for a failure before the window is up (there may be no
    console to show it)."""
    root = pcdrive_gui.tk.Tk()
    root.withdraw()
    pcdrive_gui.messagebox.showerror(
        pcdrive_gui.APP_NAME, "PC Drive could not start:\n\n" + text
        + ("\n\nThe details are in " + log if log else ""))
    root.destroy()


def main():
    log = log_to_file()
    try:
        return pcdrive_gui.main()
    except SystemExit as exc:  # a wrong option: argparse wrote why to stderr
        if exc.code not in (0, None) and log:
            show_error("wrong options", log)
        raise
    except Exception:
        text = traceback.format_exc()
        if sys.stderr is not None:
            sys.stderr.write(text)
        show_error(text.strip().splitlines()[-1], log)
        return 1


if __name__ == "__main__":
    sys.exit(main())
