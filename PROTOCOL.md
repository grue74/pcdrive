# PC Drive protocol, version 1

What an Ultimate with PC Drive and a server on a PC say to each other, on TCP port
6510 unless set otherwise. `lib/pcdrive_server.py` is the server and
`lib/pcdrive_client.py` a small client for the command line.

All integers are little-endian. One TCP connection carries strict
request/response pairs: the client sends one request and waits for its
response. The tag lets pipelining be added later without a format change.

## Frame

```
offset size  field
0      4     length   payload bytes that follow the 8-byte header
4      1     op       operation (requests); echoed in responses
5      1     status   0 in requests; result code in responses
6      2     tag      chosen by the client, echoed by the server
8      n     payload
```

The largest payload is 65536 + 64 bytes. A frame larger than that is a
protocol error, and the receiver closes the connection.

Payload types: `u8`, `u16`, `u32`, `u64`; `str` = `u16` byte count + bytes
(no terminator); `data` = the rest of the payload.

## Status codes

| code | name | FRESULT on the Ultimate |
|---|---|---|
| 0 | OK | FR_OK |
| 1 | NOT_FOUND | FR_NO_FILE |
| 2 | NO_PATH | FR_NO_PATH |
| 3 | EXISTS | FR_EXIST |
| 4 | DENIED | FR_DENIED |
| 5 | READ_ONLY | FR_WRITE_PROTECTED |
| 6 | INVALID | FR_INVALID_NAME |
| 7 | IO | FR_DISK_ERR |
| 8 | BAD_HANDLE | FR_INVALID_OBJECT |
| 9 | NOT_EMPTY | FR_DIR_NOT_EMPTY |
| 10 | NO_SPACE | FR_DISK_FULL |
| 11 | AUTH | FR_DENIED (and the client shows "wrong password") |
| 12 | UNSUPPORTED | FR_NOT_ENABLED |
| 13 | IS_DIR | FR_DENIED |
| 14 | NOT_DIR | FR_NO_PATH |
| 15 | TOO_MANY | FR_TOO_MANY_OPEN_FILES |
| 16 | PROTOCOL | FR_INT_ERR (the connection is closed) |

On an error status the payload is empty, or holds one `str` with a message for
the log.

## Paths and names

- A path is relative to the server's root, uses `/` as the separator, and has
  no leading `/`. `""` is the root.
- **Names on the wire use the character set the client asked for in HELLO**
  (the Ultimate asks for `cp437`, the same code page its FAT layer uses).
  The server maps each host name to a *wire name*: it encodes the name to that
  character set, replaces every character the set lacks with `_`, and cuts the
  result to the client's `max_name` bytes.
- **The server resolves every path one component at a time**:
  1. A component that is the exact wire name of an entry selects that entry.
  2. Otherwise, a case-insensitive match on the wire name selects it.
  3. Otherwise the result is NOT_FOUND (for the last component) or NO_PATH (for an
     earlier component).

  This keeps names stable through the firmware's `walk_path`, which matches
  names without regard to case. It makes a case-sensitive Linux folder behave
  like the FAT stick it stands in for. Names the character set can't show
  still work, because the client only ever sends back names it was given.
- When two host names map to the same wire name, the first in directory
  order wins, and the server leaves the others out of the listing.
- New names (create, mkdir, rename target) are decoded from the client's
  character set to a host name. The server refuses `.`, `..`, empty names, names
  with `/`, `\`, `:` or a control character, and, on Windows, the reserved
  device names (`CON`, `NUL`, `COM1` and so on) and names that end in a dot or a
  space.

## Containment (security)

The server never joins a client path onto the share path as text. Every
component is looked up by listing its real parent folder, so `..` or an
absolute path never reaches the OS. After lookup the real path
(`os.path.realpath`) must still be inside the share's real path. This rejects
symlinks and junctions that lead out of the share, unless
`--follow-links` is given. The server is **read-only unless started with `-w`**
(every share writable) or `--write NAME` (that share only; repeatable). With
some shares writable, HELLO reports `CAP_WRITABLE`, the read-only shares'
entries carry `A_READ_ONLY`, and writes there answer `ST_READ_ONLY`, which the
firmware maps to `FR_WRITE_PROTECTED`: no protocol or firmware change.

## Operations

| op | name | request payload | response payload |
|---|---|---|---|
| 0x01 | HELLO | u16 version (1), u16 max_name, str charset, str client, str password | u16 version, u32 caps, u32 max_io, str server_name |
| 0x02 | STAT | str path | entry (below) |
| 0x03 | LIST | str path, u32 start | u8 more, u16 count, count × entry |
| 0x04 | OPEN | str path, u8 mode | u32 handle, entry |
| 0x05 | READ | u32 handle, u64 offset, u32 len | data (shorter only at end of file) |
| 0x06 | WRITE | u32 handle, u64 offset, data | u32 written |
| 0x07 | CLOSE | u32 handle | – |
| 0x08 | TRUNCATE | u32 handle, u64 size | – |
| 0x09 | MKDIR | str path | – |
| 0x0A | DELETE | str path (file or empty folder) | – |
| 0x0B | RENAME | str from, str to | – |
| 0x0C | FSINFO | str path | u64 total bytes, u64 free bytes |
| 0x0D | PING | data | same data |
| 0x0E | SETATTR | str path, u8 attr, u8 mask | – |

`entry` = `u8 type` (0 file, 1 directory), `u8 attr` (bit 0 read-only,
bit 1 hidden), `u64 size`, `u32 mtime` (Unix seconds, UTC), `str name` (the
wire name; for STAT and OPEN, the resolved name of the last component).

Attributes follow FAT, because SoftIEC's L (lock) and hide commands and its
listings expect FAT: SETATTR sets the bits of `attr` that `mask` picks (bit 0
read-only, bit 1 hidden). A read-only file or folder can't be deleted (DENIED),
a read-only folder still takes new files, and a rename keeps the bits. The
server keeps them in Windows file attributes; elsewhere a file's read-only bit
is its write permission, macOS has a hidden flag, and what the OS can't hold (a
read-only folder, hidden on Linux) goes into a `.pcdrive_attrs` file in the
folder, which clients never see. A name starting with a dot is hidden too.

OPEN of a file for writing, then a TRUNCATE to a larger size, grows it with
zeros; the firmware does that when it seeks past the end of a file open for
writing, as FatFs `f_lseek` does (SoftIEC claims a DNP image's room so, and
JiffyDOS's MD81 positions a write channel past the end).

`caps`: bit 0 = writable share, bit 1 = the root is a list of shares.

`max_io` is the largest READ length and WRITE data the server accepts (65536
in v1). A client that asks for more gets INVALID.

OPEN `mode` bits:
- bit 0 READ
- bit 1 WRITE
- bit 2 CREATE (create it if it doesn't exist)
- bit 3 TRUNCATE
- bit 4 EXCLUSIVE (fail with EXISTS if it exists)

These map one-to-one from the firmware's FA_ flags:

| FA_ flag | OPEN mode |
|---|---|
| FA_CREATE_NEW | CREATE+EXCLUSIVE |
| FA_CREATE_ALWAYS | CREATE+TRUNCATE |
| FA_OPEN_ALWAYS | CREATE |

LIST returns as many entries as fit in one frame. If `more` is 1, the client
repeats the request with `start` = the number of entries it has so far.

HELLO must come first. Before it, any other op gets PROTOCOL. A wrong password
gets AUTH and the server closes the connection. The password travels in
plain text, as with FTP: this is a LAN protocol. Hashing it with a server
challenge can come in version 2 if wanted.

## Several shared folders

`pcdrive_server.py PATH` shares one folder as the root.
`pcdrive_server.py games=E:\C64\Games work=~/c64` shares several: the root
then holds one folder per share name (read-only; caps bit 1). Nothing else in
the protocol changes.

## Discovery (the server side is ready; the firmware doesn't use it yet)

UDP port 6510: a datagram `PCDRIVE?` gets the answer
`PCDRIVE1 <port> <server name>` from every server that hears it. The
firmware can then offer a "Search LAN" action instead of making you type an
IP address.
