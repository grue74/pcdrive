# IDE64 file manager plugins: how they work, and a tool to configure them

Researched 2026-12-23. Each claim is marked with where it comes from:
**[doc]** user's guide or plugin docs, **[src]** source code, **[rom]** read from the
IDEDOS ROM, **[test]** tried in VICE with IDEDOS 0.91 beta 1160 (`idedos20260722`).

## 1. How it works

The file manager (`MAN`) can start an external program on the file under the cursor.
Four keys do this: **RETURN, 2, 3, 4**. One file decides which plugin starts: `MAN`, type
`USR`, in the root of partition 1 on the **system drive** (`1//:MAN,USR`). The system
drive is set in the setup utility. [doc]

- The config is read only the first time the manager starts. After changing it, start the
  manager with `MAN!` to read it again. [doc]
- If RETURN matches no plugin, the file is loaded and run as usual. [doc]
- Plugins don't work on virtual drives, i.e. inside an opened disk image (0.91). [doc]

### Two kinds of plugin

| | Program plugin | Virtual filesystem driver |
|---|---|---|
| Load address | `$1000` | `$D000` |
| Examples | `SID`, `KLA`, `TXT`, `ZIP`, `VI65` | `VD64`, `VD71`, `VD81`, `VT64`, `VDFI`, `VP00` |
| What it does | Views, plays or extracts the file, then returns | Shows a disk image as a directory |
| Entry | `$1003`: A = name length, X/Y = name address, `$BA` = device. `$1000` = standalone start | Jump table `$D000`-`$D018`: init, exit, directory, command, open, load, read, write, close |
| Must leave alone | `$0800-$0FFF`, most of `$0002-$0333` | May use `$0334-$03FF` and `$D000-$FFFF` |

The file name passed to a plugin always ends with the type (`TUNE.SID,PRG`). [doc]

VD64 0.05 and later need IDEDOS 0.91; version 0.03 is for 0.90. [doc]

## 2. The `MAN,USR` format

```
2 bytes          fake load address, any value
1//PLUGINS/: 00  plugin directory: partition, full path, ending in ":"
NAME 00 PATTERN 00   ... entries for RETURN
= 00             next key
NAME 00 PATTERN 00   ... entries for key 2
= 00             ... key 3
= 00             ... key 4
00               empty line: end
```

### Matching rules

- Sections are RETURN, 2, 3, 4 in that order. A missing section means the key does
  nothing. [doc, test]
- **The first match wins**, so a `*` entry must come last in its section. [test]
- `?` is exactly one character. `*` works anywhere and more than once: `T*T*D`,
  `*.SID` and `*S*` all match `TEST.SID`. [test]
- The comma splits name and type. `*,SID` tests the type. **Without a comma the type is
  ignored**: `*.SID` matches `TEST.SID,PRG`. The type can have wildcards too
  (`*,P*`, `*,P?G`). [test]
- That is why most plugins need two patterns: `*.SID` (extension in the name) and
  `*,SID` (extension as the file type).
- Matching is case sensitive. [doc, test]
- An empty name ends the whole file; a name starting with `=` is taken as a separator.
  [rom, test]

### Size limit (not in the manual)

The manager loads the file into a fixed buffer that ends where its own working memory
starts (`$1000`), and doesn't check the length. [rom]

| IDEDOS | Buffer | Largest safe file |
|---|---|---|
| 0.91 (2025-04, 2026-01, 2026-07 betas) | `$0BED-$0FFF` | **1045 bytes** |
| 0.90 (2019-08-19) | `$0BEF-$0FFF` | **1043 bytes** (from the ROM; limit not tested) |

These figures come from the addresses. In tests 1045 bytes worked, 1046 still worked
(only the last zero spills over), and at **1100 bytes the last entries were silently
ignored**. A bigger file also overwrites the manager's variables, so other faults are
possible.

**This is already a practical problem.** A `MAN,USR` with nearly all plugins, on a disk image in use, is
1029 bytes. VD64 0.18 adds a `VP00` driver, which brings it to **1051 bytes**: too big.

## 3. The tools that exist

| Tool | How it works | Problems |
|---|---|---|
| BASIC listing in the user's guide | Edit `PRINT#` lines, run it | Type it in, edit code for each change, no checks |
| `man_usr_creator` (Perl, DJ Gruby) | Text file in, `man,usr` out | Three bugs (below), no checks, no import |
| **`manusr-gen` 0.1** (Soci, IDE64 shell 0.6) | On the C64, builds the config from one small text file per plugin | No size check, needs the shell, plugin files edited by hand |

`manusr-gen` is the closest thing to a proper tool, and it comes from the IDEDOS author.
It is easy to miss: the guide doesn't mention it, only the shell's own documentation.

Bugs confirmed by running the Perl script:
- The digit `0` becomes a zero byte, so `vp00 *,p00` corrupts the file.
- `\{a4}` style codes fail when they contain a letter.
- A text file with Windows line endings leaves `$0D` bytes in names and patterns.

### The registry format used by `manusr-gen`

One `SEQ` file per plugin package in `PLUGINS/REGISTRY`, PETSCII, lines ending in CR:

```
;SID PLAYER PLUGIN CONFIG
PRIO 2
FILE "SID"
KEY 3
MATCH "*.SID" "*,SID"
```

| Command | Meaning |
|---|---|
| `PATH "1//PLUGINS/:"` | Plugin directory (this is the default) |
| `FILE "NAME"` | Plugin file name |
| `KEY RETURN/2/3/4` | Manager key. There is no default: without it the entries are dropped |
| `PRIO 0-4` | Higher goes earlier in the section; default 2, `0` for catch-all `*` entries |
| `MATCH "A" "B"` | Adds one entry per pattern, using the values above |

Run it in the registry directory: `#MANUSR-GEN * >@//:MAN,USR`

A test compiler written from the `manusr-gen` source turned the registry files on
that disk image into a config **byte-identical** to the `MAN,USR` there. So the format and
the ordering (key, then priority, then file name order) are fully understood.

Newer packages (VD64 0.18, VI65 0.3, SGR viewer 0.6a, LNX 0.2, ID64 0.7b, music player
0.1) include a registry file. Most older ones don't.

## 4. The tool

Part of IDE64 ImageTool (`plugincore.py`, `plugingui.py`), and before that a tool of its
own, `ideplugintool.pyw`. It takes plugin releases from the `plugins` folder and puts
`man,usr` and the `plugins` directory on a disk image, or into a zip. Registry files are the
editable source, so the disk also works with Soci's `MANUSR-GEN`.

Tested in VICE (2026-12-23) with the zip unpacked on an empty CFS disk: RETURN on a `.d64`
opened it with VD64 0.18 (IDEDOS 0.91), and key 3 started the text viewer (0.91 and 0.90).

## 5. Sources

- [IDEDOS 0.91 beta user's guide](https://singularcrew.hu/idedos/beta/IDE64_users_guide_beta.pdf), chapter 9, and the [0.90 guide](https://singularcrew.hu/idedos/IDE64_users_guide.pdf)
- [IDEDOS beta page and changelog](https://singularcrew.hu/idedos/beta/)
- [Plugin downloads](https://singularcrew.hu/ide64warez/appz); the IDE64 shell with `manusr-gen` is under System there
- [Plugins howto by DJ Gruby](https://ide64.org/plugins_ide64_howto.txt), [man_usr_creator](https://ide64.org/man_usr_creator.zip)
- [Plugins pack 2012](https://news.ide64.org/2012/11/plugins-pack-2012.html)
- [Programming IDE64 compatible applications](https://ide64.org/guide.html)
