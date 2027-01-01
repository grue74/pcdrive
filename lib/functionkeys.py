# SPDX-License-Identifier: GPL-2.0-or-later
"""The function keys of IDEDOS, and the BASIC program BOOT,PRG that sets them.

IDEDOS starts 1//:BOOT,PRG at power on, when the setup says so. The program gives the
eight texts to the IDEDOS command DEF, in the order F1 F3 F5 F7 F2 F4 F6 F8. Tested with
IDEDOS 0.90 and 0.91:

- a RETURN ends a key: it is pressed, and anything after it is lost;
- all keys together have room for 120 characters, returns included. With more, 0.91
  keeps the old keys, mostly without an error, and 0.90 garbles the last keys.
"""

import re

from plugincore import ConfigError, from_petscii, to_petscii

MAX_CHARS = 120
LINE = 80  # what BASIC takes as one line on the screen
DEF_ORDER = (0, 2, 4, 6, 1, 3, 5, 7)  # F1 F3 F5 F7 F2 F4 F6 F8
NAMES = ["F%d" % n for n in range(1, 9)]

# from the IDEDOS ROM: (text, press RETURN)
DEFAULTS = [("^!*,P", True), ("%:*", True), ("{93}@$", True), ("{93}@$*=P{9d}", False),
            ("L{c9}", True), ("LL", True), ("R{d5}:", True), ("M{c1}", True)]

T_DEF, T_PRINT, T_NEW, T_CHR, T_PLUS, T_EQUAL = 0x96, 0x99, 0xA2, 0xC7, 0xAA, 0xB2
T_END, T_LET, T_REM, T_FN = 0x80, 0x88, 0x8F, 0xA5


# --- the keys --------------------------------------------------------------

def key_bytes(keys):
    """What DEF gets for F1 to F8; keys is a list of (text, press RETURN)."""
    out = []
    for name, (text, enter) in zip(NAMES, keys):
        try:
            data = to_petscii(text)
        except ConfigError as e:
            raise ConfigError("%s: %s" % (name, e))
        if b"\r" in data:
            raise ConfigError("%s: a RETURN ends the key. Tick RETURN instead, and put : between "
                              "commands" % name)
        out.append(data + (b"\r" if enter else b""))
    return out


def size(keys):
    return sum(map(len, key_bytes(keys)))


def problems(keys):
    """(errors, warnings) as lists of text."""
    try:
        data = key_bytes(keys)
    except ConfigError as e:
        return [str(e)], []
    errors, warnings = [], []
    total = sum(map(len, data))
    if total > MAX_CHARS:
        errors.append("The function keys are %d characters too long: IDEDOS has room for %d in all, "
                      "returns included" % (total - MAX_CHARS, MAX_CHARS))
    for name, text in zip(NAMES, data):
        shown = sum(b & 0x7F >= 0x20 for b in text)
        if shown > LINE and text.endswith(b"\r"):
            warnings.append("%s is %d characters: BASIC takes only %d as one command" % (name, shown, LINE))
    return errors, warnings


# --- writing BOOT ----------------------------------------------------------

def _parts(data):
    """The text as pieces of a BASIC expression: "ABC" and CHR$(13)."""
    parts, plain = [], b""
    for b in data:
        if b == 34 or b & 0x7F < 0x20:
            if plain:
                parts.append(b'"' + plain + b'"')
                plain = b""
            parts.append(b"%c(%d)" % (T_CHR, b))
        else:
            plain += bytes([b])
    if plain or not parts:
        parts.append(b'"' + plain + b'"')
    return parts


def make_boot(keys):
    """The bytes of BOOT,PRG."""
    errors = problems(keys)[0]
    if errors:
        raise ConfigError("\n".join(errors))
    lines = []
    for name, data in zip(NAMES, key_bytes(keys)):
        variable = name.encode() + b"$"
        text = variable + b"%c" % T_EQUAL
        first = True
        for part in _parts(data):
            if len(text) + len(part) > 200:  # a BASIC line must stay below 256 bytes
                lines.append(text)
                text, first = variable + b"%c" % T_EQUAL + variable, False
            text += (b"" if first else b"%c" % T_PLUS) + part
            first = False
        lines.append(text)
    lines.append(b"%c" % T_DEF + b",".join(NAMES[i].encode() + b"$" for i in DEF_ORDER))
    lines.append(b'%c%c(145)"   "%c(145)%c(145);' % (T_PRINT, T_CHR, T_CHR, T_CHR))  # wipes the RUN
    lines.append(b"%c" % T_NEW)
    out, address = b"", 0x0801
    for number, text in enumerate(lines, 1):
        address += len(text) + 5
        out += address.to_bytes(2, "little") + (number * 10).to_bytes(2, "little") + text + b"\0"
    return b"\x01\x08" + out + b"\0\0"


# --- reading BOOT ----------------------------------------------------------

def _lines(program):
    """[(line number, tokens)] of a BASIC program file."""
    at, out = 2, []
    while program[at + 1:at + 2] not in (b"", b"\0"):  # the high byte of the link
        end = program.find(b"\0", at + 4)
        if end < 0:
            raise ConfigError("This is not a BASIC program")
        out.append((int.from_bytes(program[at + 2:at + 4], "little"), program[at + 4:end]))
        at = end + 1
    if not out:
        raise ConfigError("This is not a BASIC program")
    return out


def _split(text, mark):
    """Split at a character outside quotes."""
    out, quoted = [b""], False
    for b in text:
        quoted ^= b == 34
        if b == mark and not quoted:
            out.append(b"")
        else:
            out[-1] += bytes([b])
    return out


def _value(expression, variables):
    """A text expression of "...", CHR$(n), + and variables; None for anything else."""
    out = b""
    for part in _split(expression, T_PLUS):
        part = part.strip(b" ")
        text = re.fullmatch(rb'"([^"]*)"?', part, re.S)
        code = re.fullmatch(rb"\xc7 *\( *(?:(\d+)|\$([0-9A-F]+)) *\)", part)
        if text:
            out += text.group(1)
        elif code:
            n = int(code.group(1)) if code.group(1) else int(code.group(2), 16)
            if n > 255:
                return None
            out += bytes([n])
        elif re.fullmatch(rb"[A-Z][A-Z0-9 ]*\$", part):
            value = variables.get(_name(part), b"")
            if value is None:
                return None
            out += value
        else:
            return None
    return out


def _name(variable):
    return variable.replace(b" ", b"")[:-1][:2]  # BASIC looks at two characters


def _only_wipes(statement):
    """A PRINT of nothing but spaces and cursor movements."""
    text = re.sub(rb"\xc7 *\( *(\d+) *\)", lambda m: bytes([int(m.group(1)) & 255]), statement[1:])
    return all(b in b' ";' or b & 0x7F < 0x20 for b in text)


def read_boot(program):
    """(keys, notes) from a BASIC program that has a DEF with eight texts."""
    variables, keys, others, notes = {}, None, [], []
    for number, line in _lines(program):
        for statement in _split(line, ord(":")):
            statement = statement.strip(b" ")
            if not statement or statement[0] in (T_NEW, T_END):
                continue
            if statement[0] == T_REM:
                break
            let = re.fullmatch(rb"\x88? *([A-Z][A-Z0-9 ]*\$) *\xb2(.*)", statement, re.S)
            if let:
                variables[_name(let.group(1))] = _value(let.group(2), variables)
            elif statement[0] == T_DEF and statement[1:].strip(b" ")[:1] != b"%c" % T_FN:
                texts = [_value(e, variables) for e in _split(statement[1:], ord(","))]
                if len(texts) != 8:
                    raise ConfigError("DEF in line %d doesn't have 8 texts" % number)
                keys = [None] * 8
                for i, text in zip(DEF_ORDER, texts):
                    if text is None:
                        raise ConfigError("%s is worked out in a way this tool can't read" % NAMES[i])
                    keys[i] = text
            elif not (statement[0] == T_PRINT and _only_wipes(statement)) and number not in others:
                others.append(number)
    if keys is None:
        raise ConfigError("There is no DEF command for the function keys in this program")
    if others:
        notes.append("The program does other things too, in line %s. A BOOT made here only sets the "
                     "function keys." % ", ".join(map(str, others)))
    out = []
    for name, text in zip(NAMES, keys):
        text, enter, rest = text.partition(b"\r")
        if rest:
            notes.append("%s had text after its RETURN, which IDEDOS ignores: left out" % name)
        if b"\0" in text:
            raise ConfigError("%s has a character 0, which ends the key" % name)
        out.append((from_petscii(text), bool(enter)))
    return out, notes
