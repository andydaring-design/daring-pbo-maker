#!/usr/bin/env python3
"""dzpbo - a Linux-friendly PBO tool for DayZ modding (Addon Builder replacement).

  pack     folder -> .pbo  (prefix, filters, config.cpp -> config.bin, signing)
  unpack   .pbo -> folder  (writes $PBOPREFIX$)
  list     show what is inside a .pbo
  rapify   config.cpp -> config.bin
  derap    config.bin -> config.cpp
  keygen   create name.biprivatekey + name.bikey
  sign     sign a .pbo with a .biprivatekey (writes .bisign next to it)
  verify   check a .pbo's .bisign against a .bikey
  gui      Addon Builder style window (needs python3-tk)

Pure Python 3, no extra packages. Run `dzpbo.py <command> -h` for options.
"""

import argparse
import fnmatch
import hashlib
import io
import json
import os
import re
import secrets
import struct
import sys
import time

VERSION = "1.1"

DEFAULT_EXCLUDE = [
    "*.blend", "*.blend1", "*.blend@", "*.psd", "*.xcf", "*.kra", "*.bak", "*.tmp", "*.log",
    "*.pbo", "*.bisign", "*.bikey", "*.biprivatekey", "thumbs.db", "desktop.ini", ".ds_store",
    ".git/*", ".svn/*", ".vscode/*", "*/.git/*", "$PBOPREFIX$", "$PREFIX$", "*.dep",
]

# ---------------------------------------------------------------------------
# Binary helpers
# ---------------------------------------------------------------------------


def u32(v):
    return struct.pack("<I", v & 0xFFFFFFFF)


def read_cstring(f):
    out = bytearray()
    while True:
        c = f.read(1)
        if not c or c == b"\0":
            return out.decode("utf-8", "replace")
        out += c


def cstring(s):
    return s.encode("utf-8") + b"\0"


def write_compressed_int(v):
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def read_compressed_int(f):
    v, shift = 0, 0
    while True:
        b = f.read(1)[0]
        v |= (b & 0x7F) << shift
        if not b & 0x80:
            return v
        shift += 7


# ---------------------------------------------------------------------------
# Config preprocessor
# ---------------------------------------------------------------------------

class ConfigError(Exception):
    pass


_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def strip_comments(text):
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n:
                if text[j] == '"':
                    if j + 1 < n and text[j + 1] == '"':
                        j += 2
                        continue
                    break
                if text[j] == "\n":
                    break
                j += 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            seg = text[i:(n if j < 0 else j + 2)]
            out.append("\n" * seg.count("\n"))
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


class Preprocessor:
    def __init__(self, include_roots=(), defines=None):
        self.include_roots = [r for r in include_roots if r]
        self.macros = dict(defines or {})   # name -> (params or None, body)

    def resolve(self, name, current_dir):
        name = name.strip()
        rel = name.replace("\\", "/")
        cands = []
        if not name.startswith("\\"):
            cands.append(os.path.join(current_dir, rel))
        for root in self.include_roots:
            cands.append(os.path.join(root, rel.lstrip("/")))
        for c in cands:
            hit = _case_insensitive(c)
            if hit:
                return hit
        raise ConfigError("Cannot find #include \"%s\" (tried %s). Set the project root (P: drive)."
                          % (name, ", ".join(cands)))

    def process_file(self, path, depth=0):
        if depth > 32:
            raise ConfigError("#include nested too deeply at " + path)
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            text = f.read()
        return self.process(text, os.path.dirname(path), depth)

    def process(self, text, current_dir, depth=0):
        text = strip_comments(text.replace("\r\n", "\n").replace("\r", "\n"))
        text = re.sub(r"\\\n", "", text)              # line continuations
        out, stack = [], []                          # stack of (active, seen_true)
        active = True
        for line in text.split("\n"):
            s = line.strip()
            if s.startswith("#"):
                parts = s[1:].strip().split(None, 1)
                d = parts[0] if parts else ""
                arg = parts[1].strip() if len(parts) > 1 else ""
                if d in ("ifdef", "ifndef"):
                    cond = (arg in self.macros) == (d == "ifdef")
                    stack.append((active, cond))
                    active = active and cond
                elif d == "else":
                    if not stack:
                        raise ConfigError("#else without #if")
                    outer, cond = stack[-1]
                    active = outer and not cond
                elif d == "endif":
                    if not stack:
                        raise ConfigError("#endif without #if")
                    active = stack.pop()[0]
                elif d == "if":
                    raise ConfigError("#if expressions are not supported")
                elif not active:
                    pass
                elif d == "include":
                    m = re.match(r'["<](.*)[">]', arg)
                    if not m:
                        raise ConfigError("Bad #include: " + s)
                    out.append(self.process_file(self.resolve(m.group(1), current_dir), depth + 1))
                elif d == "define":
                    m = re.match(r"([A-Za-z_]\w*)(\(([^)]*)\))?\s*(.*)$", arg, re.S)
                    if not m:
                        raise ConfigError("Bad #define: " + s)
                    params = [p.strip() for p in m.group(3).split(",")] if m.group(2) else None
                    if params == [""]:
                        params = []
                    self.macros[m.group(1)] = (params, m.group(4))
                elif d == "undef":
                    self.macros.pop(arg, None)
                else:
                    pass  # unknown directives (e.g. #pragma) are ignored
                out.append("")
                continue
            out.append(self.expand(line) if active else "")
        if stack:
            raise ConfigError("Missing #endif")
        return "\n".join(out)

    def expand(self, text, depth=0):
        if not self.macros or depth > 16:
            return text
        out, i, n = [], 0, len(text)
        changed = False
        while i < n:
            c = text[i]
            if c == '"':
                j = i + 1
                while j < n:
                    if text[j] == '"':
                        if j + 1 < n and text[j + 1] == '"':
                            j += 2
                            continue
                        break
                    j += 1
                out.append(text[i:j + 1])
                i = j + 1
                continue
            m = _IDENT.match(text, i)
            if m and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
                name = m.group(0)
                if name in self.macros:
                    params, body = self.macros[name]
                    if params is None:
                        out.append(body)
                        i = m.end()
                        changed = True
                        continue
                    k = m.end()
                    while k < n and text[k] in " \t":
                        k += 1
                    if k < n and text[k] == "(":
                        args, k = _split_args(text, k)
                        out.append(_substitute(body, params, args))
                        i = k
                        changed = True
                        continue
                out.append(name)
                i = m.end()
                continue
            out.append(c)
            i += 1
        res = "".join(out)
        return self.expand(res, depth + 1) if changed else res


def _split_args(text, k):
    depth, args, cur, k = 0, [], [], k + 1
    while k < len(text):
        c = text[k]
        if c == '"':
            j = text.find('"', k + 1)
            j = len(text) - 1 if j < 0 else j
            cur.append(text[k:j + 1])
            k = j + 1
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0 and c == ")":
                args.append("".join(cur).strip())
                return args, k + 1
            depth -= 1
        elif c == "," and depth == 0:
            args.append("".join(cur).strip())
            cur = []
            k += 1
            continue
        cur.append(c)
        k += 1
    raise ConfigError("Unclosed macro call")


def _substitute(body, params, args):
    amap = dict(zip(params, args + [""] * (len(params) - len(args))))
    body = body.replace("##", "\x01")                       # token paste, handled last
    body = re.sub(r"#\s*([A-Za-z_]\w*)",                     # #param -> "value"
                  lambda m: '"%s"' % amap[m.group(1)] if m.group(1) in amap else m.group(0), body)
    body = re.sub(r"\b([A-Za-z_]\w*)\b", lambda m: amap.get(m.group(1), m.group(1)), body)
    return re.sub(r"\s*\x01\s*", "", body)


def _case_insensitive(path):
    if os.path.exists(path):
        return path
    parts = os.path.normpath(path).split(os.sep)
    cur = os.sep if path.startswith(os.sep) else "."
    for p in parts:
        if not p:
            continue
        try:
            names = os.listdir(cur)
        except OSError:
            return None
        hit = next((x for x in names if x.lower() == p.lower()), None)
        if hit is None:
            return None
        cur = os.path.join(cur, hit)
    return cur


# ---------------------------------------------------------------------------
# Config parser  ->  entries
#   ('class', name, base, [entries]) | ('extern', name) | ('delete', name)
#   ('value', name, v) | ('array', name, [items], append)
# ---------------------------------------------------------------------------

class Parser:
    def __init__(self, text, src="config"):
        self.t, self.i, self.src = text, 0, src

    def err(self, msg):
        line = self.t.count("\n", 0, self.i) + 1
        raise ConfigError("%s line %d: %s" % (self.src, line, msg))

    def skip_ws(self):
        while self.i < len(self.t) and self.t[self.i] in " \t\r\n":
            self.i += 1

    def peek(self):
        self.skip_ws()
        return self.t[self.i] if self.i < len(self.t) else ""

    def expect(self, c):
        if self.peek() != c:
            self.err("expected '%s', found '%s'" % (c, self.t[self.i:self.i + 20].split("\n")[0]))
        self.i += 1

    def ident(self):
        self.skip_ws()
        m = re.compile(r"[A-Za-z0-9_]+").match(self.t, self.i)
        if not m:
            self.err("expected a name, found '%s'" % self.t[self.i:self.i + 20].split("\n")[0])
        self.i = m.end()
        return m.group(0)

    def parse(self):
        entries = self.body(top=True)
        return entries

    def body(self, top=False):
        entries = []
        while True:
            c = self.peek()
            if c == "":
                if top:
                    return entries
                self.err("unexpected end of file (missing '}')")
            if c == "}":
                if top:
                    self.err("unexpected '}'")
                return entries
            if c == ";":
                self.i += 1
                continue
            word = self.ident()
            if word == "class":
                name = self.ident()
                c = self.peek()
                if c == ";":
                    self.i += 1
                    entries.append(("extern", name))
                    continue
                base = ""
                if c == ":":
                    self.i += 1
                    base = self.ident()
                self.expect("{")
                sub = self.body()
                self.expect("}")
                if self.peek() == ";":
                    self.i += 1
                entries.append(("class", name, base, sub))
            elif word == "delete":
                name = self.ident()
                self.expect(";")
                entries.append(("delete", name))
            else:
                name = word
                if self.peek() == "[":
                    self.i += 1
                    self.expect("]")
                    append = False
                    if self.peek() == "+":
                        self.i += 1
                        append = True
                    self.expect("=")
                    self.expect("{")
                    items = self.array()
                    if self.peek() == ";":
                        self.i += 1
                    entries.append(("array", name, items, append))
                else:
                    self.expect("=")
                    raw = self.raw_until(";}")
                    if self.peek() == ";":
                        self.i += 1
                    entries.append(("value", name, convert_scalar(raw)))

    def array(self):
        items = []
        while True:
            c = self.peek()
            if c == "}":
                self.i += 1
                return items
            if c == ",":
                self.i += 1
                continue
            if c == "{":
                self.i += 1
                items.append(self.array())
                continue
            if c == "":
                self.err("unexpected end of file in array")
            items.append(convert_scalar(self.raw_until(",}")))

    def raw_until(self, stops):
        self.skip_ws()
        start, n = self.i, len(self.t)
        parts = []
        while self.i < n and self.t[self.i] not in stops:
            if self.t[self.i] == '"':
                j = self.i + 1
                while j < n:
                    if self.t[j] == '"':
                        if j + 1 < n and self.t[j + 1] == '"':
                            j += 2
                            continue
                        break
                    j += 1
                self.i = j + 1
            elif self.t[self.i] == "\n" and stops == ";}":
                # tolerate a missing ';' at end of line
                rest = self.t[self.i:].lstrip()
                if rest[:1] not in ("", ";"):
                    break
                self.i += 1
            else:
                self.i += 1
        parts = self.t[start:self.i].strip()
        return parts


_INT = re.compile(r"^-?\d+$")
_HEX = re.compile(r"^0x[0-9a-fA-F]+$")
_FLOAT = re.compile(r"^-?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?$")


def convert_scalar(raw):
    raw = raw.strip()
    if raw.startswith('"'):
        # one or more quoted strings (adjacent ones are joined)
        out, i, n = [], 0, len(raw)
        while i < n:
            if raw[i] == '"':
                j, buf = i + 1, []
                while j < n:
                    if raw[j] == '"':
                        if j + 1 < n and raw[j + 1] == '"':
                            buf.append('"')
                            j += 2
                            continue
                        break
                    buf.append(raw[j])
                    j += 1
                out.append("".join(buf))
                i = j + 1
            else:
                i += 1
        return "".join(out)
    if _INT.match(raw):
        v = int(raw)
        if -2 ** 31 <= v < 2 ** 31:
            return v
        return float(v)
    if _HEX.match(raw):
        v = int(raw, 16)
        return v - 2 ** 32 if v >= 2 ** 31 else v
    if _FLOAT.match(raw):
        return float(raw)
    return raw   # unquoted words are strings, as in the game's own parser


# ---------------------------------------------------------------------------
# Rapify / derapify
# ---------------------------------------------------------------------------

def _write_array(items):
    out = bytearray(write_compressed_int(len(items)))
    for it in items:
        if isinstance(it, list):
            out += b"\x03" + _write_array(it)
        elif isinstance(it, bool):
            out += b"\x02" + struct.pack("<i", int(it))
        elif isinstance(it, int):
            out += b"\x02" + struct.pack("<i", it)
        elif isinstance(it, float):
            out += b"\x01" + struct.pack("<f", it)
        else:
            out += b"\x00" + cstring(str(it))
    return bytes(out)


def rapify(entries):
    buf = bytearray(b"\0raP" + u32(0) + u32(8) + u32(0))

    def write_body(parent, ents):
        buf.extend(cstring(parent))
        buf.extend(write_compressed_int(len(ents)))
        patches = []
        for e in ents:
            kind, name = e[0], e[1]
            if kind == "class":
                buf.extend(b"\x00" + cstring(name))
                patches.append((len(buf), e))
                buf.extend(u32(0))
            elif kind == "value":
                v = e[2]
                if isinstance(v, int) and not isinstance(v, bool):
                    buf.extend(b"\x01\x02" + cstring(name) + struct.pack("<i", v))
                elif isinstance(v, float):
                    buf.extend(b"\x01\x01" + cstring(name) + struct.pack("<f", v))
                else:
                    buf.extend(b"\x01\x00" + cstring(name) + cstring(str(v)))
            elif kind == "array":
                if e[3]:
                    buf.extend(b"\x05" + u32(1) + cstring(name) + _write_array(e[2]))
                else:
                    buf.extend(b"\x02" + cstring(name) + _write_array(e[2]))
            elif kind == "extern":
                buf.extend(b"\x03" + cstring(name))
            elif kind == "delete":
                buf.extend(b"\x04" + cstring(name))
        for pos, e in patches:
            buf[pos:pos + 4] = u32(len(buf))
            write_body(e[2], e[3])

    write_body("", entries)
    buf[12:16] = u32(len(buf))
    buf.extend(u32(0))      # no enums
    return bytes(buf)


def _read_array(f):
    n = read_compressed_int(f)
    items = []
    for _ in range(n):
        t = f.read(1)[0]
        if t == 0:
            items.append(read_cstring(f))
        elif t == 1:
            items.append(struct.unpack("<f", f.read(4))[0])
        elif t == 2:
            items.append(struct.unpack("<i", f.read(4))[0])
        elif t == 3:
            items.append(_read_array(f))
        elif t == 4:
            items.append(read_cstring(f))   # variable
        else:
            raise ConfigError("Unknown array element type %d" % t)
    return items


def derapify(data):
    if data[:4] != b"\0raP":
        raise ConfigError("Not a rapified config (missing raP header)")
    f = io.BytesIO(data)

    def read_body(offset):
        f.seek(offset)
        parent = read_cstring(f)
        n = read_compressed_int(f)
        ents = []
        for _ in range(n):
            t = f.read(1)[0]
            if t == 0:
                name = read_cstring(f)
                off = struct.unpack("<I", f.read(4))[0]
                ents.append(["class", name, None, off])
            elif t == 1:
                sub = f.read(1)[0]
                name = read_cstring(f)
                if sub == 0 or sub == 4:
                    v = read_cstring(f)
                elif sub == 1:
                    v = struct.unpack("<f", f.read(4))[0]
                elif sub == 2:
                    v = struct.unpack("<i", f.read(4))[0]
                else:
                    raise ConfigError("Unknown value type %d" % sub)
                ents.append(("value", name, v))
            elif t == 2:
                name = read_cstring(f)
                ents.append(("array", name, _read_array(f), False))
            elif t == 3:
                ents.append(("extern", read_cstring(f)))
            elif t == 4:
                ents.append(("delete", read_cstring(f)))
            elif t == 5:
                f.read(4)
                name = read_cstring(f)
                ents.append(("array", name, _read_array(f), True))
            else:
                raise ConfigError("Unknown entry type %d at %d" % (t, f.tell() - 1))
        out = []
        for e in ents:
            if e[0] == "class":
                base, sub = read_body(e[3])
                out.append(("class", e[1], base, sub))
            else:
                out.append(e)
        return parent, out

    return read_body(16)[1]


def _fmt_scalar(v):
    if isinstance(v, float):
        s = "%.9g" % v
        for digits in range(6, 10):            # shortest text that is the same float32
            t = "%.*g" % (digits, v)
            if struct.pack("<f", float(t)) == struct.pack("<f", v):
                s = t
                break
        if "." not in s and "e" not in s and "inf" not in s and "nan" not in s:
            s += ".0"
        return s
    if isinstance(v, int):
        return str(v)
    return '"%s"' % str(v).replace('"', '""')


def _fmt_array(items):
    return "{" + ",".join(_fmt_array(i) if isinstance(i, list) else _fmt_scalar(i) for i in items) + "}"


def entries_to_text(entries, indent=0):
    tab = "\t" * indent
    out = []
    for e in entries:
        k = e[0]
        if k == "class":
            head = "%sclass %s%s" % (tab, e[1], (": " + e[2]) if e[2] else "")
            if e[3]:
                out.append(head)
                out.append(tab + "{")
                out.append(entries_to_text(e[3], indent + 1))
                out.append(tab + "};")
            else:
                out.append(head + " {};")
        elif k == "extern":
            out.append("%sclass %s;" % (tab, e[1]))
        elif k == "delete":
            out.append("%sdelete %s;" % (tab, e[1]))
        elif k == "value":
            out.append("%s%s = %s;" % (tab, e[1], _fmt_scalar(e[2])))
        elif k == "array":
            out.append("%s%s[] %s= %s;" % (tab, e[1], "+" if e[3] else "", _fmt_array(e[2])))
    return "\n".join(out)


def rapify_file(path, include_roots=()):
    pp = Preprocessor(include_roots)
    text = pp.process_file(path)
    entries = Parser(text, os.path.basename(path)).parse()
    return rapify(entries)


# ---------------------------------------------------------------------------
# PBO read / write
# ---------------------------------------------------------------------------

MIME_VERS = 0x56657273
MIME_CPRS = 0x43707273


def lzss_decompress(data, outlen):
    out = bytearray()
    i = 0
    while len(out) < outlen and i < len(data):
        flags = data[i]
        i += 1
        for bit in range(8):
            if len(out) >= outlen or i >= len(data):
                break
            if flags & (1 << bit):
                out.append(data[i])
                i += 1
            else:
                b1, b2 = data[i], data[i + 1]
                i += 2
                rpos = len(out) - (b1 | ((b2 & 0xF0) << 4))
                for _ in range((b2 & 0x0F) + 3):
                    out.append(out[rpos] if 0 <= rpos < len(out) else 0x20)
                    rpos += 1
    return bytes(out[:outlen])


class PBO:
    def __init__(self):
        self.ext = {}            # header extensions (prefix, ...)
        self.files = []          # list of (name, bytes, timestamp)
        self.checksum = None
        self.computed = None

    @classmethod
    def read(cls, path):
        p = cls()
        with open(path, "rb") as f:
            data = f.read()
        f = io.BytesIO(data)
        headers = []
        first = True
        while True:
            name = read_cstring(f)
            mime, orig, _res, ts, size = struct.unpack("<5I", f.read(20))
            if name == "" and mime == MIME_VERS:
                while True:
                    k = read_cstring(f)
                    if not k:
                        break
                    p.ext[k] = read_cstring(f)
                first = False
                continue
            if name == "":
                break
            headers.append((name, mime, orig, ts, size))
            first = False
        pos = f.tell()
        for name, mime, orig, ts, size in headers:
            blob = data[pos:pos + size]
            pos += size
            if mime == MIME_CPRS and orig and orig != size:
                blob = lzss_decompress(blob, orig)
            p.files.append((name, blob, ts))
        if len(data) >= pos + 21 and data[pos] == 0:
            p.checksum = data[pos + 1:pos + 21]
        p.computed = hashlib.sha1(data[:pos]).digest()
        return p

    def to_bytes(self):
        out = bytearray()
        out += b"\0" + struct.pack("<5I", MIME_VERS, 0, 0, 0, 0)
        for k, v in self.ext.items():
            out += cstring(k) + cstring(v)
        out += b"\0"
        for name, blob, ts in self.files:
            out += cstring(name) + struct.pack("<5I", 0, len(blob), 0, ts, len(blob))
        out += b"\0" + struct.pack("<5I", 0, 0, 0, 0, 0)
        for _, blob, _ in self.files:
            out += blob
        digest = hashlib.sha1(out).digest()
        self.checksum = digest
        return bytes(out) + b"\0" + digest


# ---------------------------------------------------------------------------
# Signing (BI keys, v3 signatures)
# ---------------------------------------------------------------------------

_SMALL_PRIMES = [p for p in range(3, 2000, 2) if all(p % d for d in range(3, int(p ** 0.5) + 1, 2))]


def _is_probable_prime(n, rounds=40):
    if n < 2:
        return False
    for p in _SMALL_PRIMES:
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(rounds):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _gen_prime(bits, e):
    while True:
        c = secrets.randbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if _is_probable_prime(c) and (c - 1) % e != 0:
            return c


def _le(n, size):
    return n.to_bytes(size, "little")


class BIKey:
    def __init__(self, name, n, e=65537, bits=1024, d=None, p=None, q=None):
        self.name, self.n, self.e, self.bits = name, n, e, bits
        self.d, self.p, self.q = d, p, q

    @classmethod
    def generate(cls, name, bits=1024):
        e = 65537
        while True:
            p = _gen_prime(bits // 2, e)
            q = _gen_prime(bits // 2, e)
            n = p * q
            if p != q and n.bit_length() == bits:
                break
        d = pow(e, -1, (p - 1) * (q - 1))
        return cls(name, n, e, bits, d, p, q)

    def public_blob(self):
        L = self.bits // 8
        return (b"\x06\x02\x00\x00\x00\x24\x00\x00RSA1" + u32(self.bits) + u32(self.e) + _le(self.n, L))

    def bikey_bytes(self):
        L = self.bits // 8
        return cstring(self.name) + u32(L + 20) + self.public_blob()

    def private_bytes(self):
        L, H = self.bits // 8, self.bits // 16
        p, q, d = self.p, self.q, self.d
        blob = (b"\x07\x02\x00\x00\x00\x24\x00\x00RSA2" + u32(self.bits) + u32(self.e) + _le(self.n, L)
                + _le(p, H) + _le(q, H) + _le(d % (p - 1), H) + _le(d % (q - 1), H)
                + _le(pow(q, -1, p), H) + _le(d, L))
        return cstring(self.name) + u32(H * 9 + 20) + blob

    @classmethod
    def read(cls, path):
        with open(path, "rb") as fh:
            f = io.BytesIO(fh.read())
        name = read_cstring(f)
        f.read(4)
        head = f.read(8)
        magic = f.read(4)
        bits, e = struct.unpack("<II", f.read(8))
        L, H = bits // 8, bits // 16
        n = int.from_bytes(f.read(L), "little")
        if magic == b"RSA2":
            p = int.from_bytes(f.read(H), "little")
            q = int.from_bytes(f.read(H), "little")
            f.read(H * 3)
            d = int.from_bytes(f.read(L), "little")
            return cls(name, n, e, bits, d, p, q)
        if magic != b"RSA1":
            raise ValueError("%s is not a BI key" % path)
        return cls(name, n, e, bits)


def _pad_hash(h, size):
    v = b"\x00\x01" + b"\xff" * (size - 36 - 2) + \
        b"\x00\x30\x21\x30\x09\x06\x05\x2b\x0e\x03\x02\x1a\x05\x00\x04\x14" + h
    return int.from_bytes(v, "big")


V3_HASHED = {"sqf", "inc", "bikb", "ext", "fsm", "sqm", "hpp", "cfg", "sqs", "h", "sqfc"}


def _sign_hashes(pbo):
    def prefix_bytes():
        pre = pbo.ext.get("prefix", "")
        if not pre:
            return b""
        return pre.encode() + (b"" if pre.endswith("\\") else b"\\")

    nh = hashlib.sha1()
    for name, blob in sorted(((n.lower(), b) for n, b, _ in pbo.files), key=lambda x: x[0]):
        if blob:
            nh.update(name.encode())
    namehash = nh.digest()
    fh, nothing = hashlib.sha1(), True
    for name, blob, _ in pbo.files:
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext in V3_HASHED:
            fh.update(blob)
            nothing = False
    if nothing:
        fh.update(b"gnaboz")
    filehash = fh.digest()
    hash1 = pbo.computed or pbo.checksum
    hash2 = hashlib.sha1(hash1 + namehash + prefix_bytes()).digest()
    hash3 = hashlib.sha1(filehash + namehash + prefix_bytes()).digest()
    return hash1, hash2, hash3


def sign_pbo(pbo_path, key):
    pbo = PBO.read(pbo_path)
    if pbo.checksum is None or pbo.checksum != pbo.computed:
        raise ValueError("PBO checksum is missing or wrong (damaged file?)")
    L = key.bits // 8
    sigs = [pow(_pad_hash(h, L), key.d, key.n) for h in _sign_hashes(pbo)]
    out = (cstring(key.name) + u32(L + 20) + key.public_blob()
           + u32(L) + _le(sigs[0], L) + u32(3) + u32(L) + _le(sigs[1], L) + u32(L) + _le(sigs[2], L))
    path = "%s.%s.bisign" % (pbo_path, key.name)
    with open(path, "wb") as f:
        f.write(out)
    return path


def verify_pbo(pbo_path, bisign_path, key):
    pbo = PBO.read(pbo_path)
    if pbo.checksum != pbo.computed:
        return False, "PBO contents do not match its checksum (file changed or damaged)"
    with open(bisign_path, "rb") as fh:
        f = io.BytesIO(fh.read())
    read_cstring(f)
    f.read(4 + 8 + 4)
    bits, _e = struct.unpack("<II", f.read(8))
    L = bits // 8
    n = int.from_bytes(f.read(L), "little")
    if n != key.n:
        return False, "signature was made with a different key"
    s1 = int.from_bytes(f.read(struct.unpack("<I", f.read(4))[0]), "little")
    struct.unpack("<I", f.read(4))
    s2 = int.from_bytes(f.read(struct.unpack("<I", f.read(4))[0]), "little")
    s3 = int.from_bytes(f.read(struct.unpack("<I", f.read(4))[0]), "little")
    for i, (s, h) in enumerate(zip((s1, s2, s3), _sign_hashes(pbo)), 1):
        if pow(s, key.e, key.n) != _pad_hash(h, L):
            return False, "hash %d does not match (PBO changed after signing?)" % i
    return True, "signature OK"


# ---------------------------------------------------------------------------
# Pack / unpack
# ---------------------------------------------------------------------------

def _matches(rel, patterns):
    low = rel.lower()
    base = low.rsplit("/", 1)[-1]
    for p in patterns:
        p = p.strip().lower().replace("\\", "/")
        if not p:
            continue
        if fnmatch.fnmatch(low, p) or fnmatch.fnmatch(base, p):
            return True
        if p.endswith("/*") and ("/" + low).find("/" + p[:-1]) >= 0:
            return True     # a folder anywhere in the tree, e.g. .git/*
    return False


def read_prefix(folder):
    for n in ("$PBOPREFIX$", "$PBOPREFIX$.txt", "$PREFIX$"):
        p = os.path.join(folder, n)
        if os.path.isfile(p):
            with open(p, encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    if "=" in line and line.split("=", 1)[0].strip().lower() == "prefix":
                        return line.split("=", 1)[1].strip()
                    if "=" not in line:
                        return line
    return os.path.basename(os.path.normpath(folder))


def pack(folder, out_path=None, prefix=None, binarize_config=True, rapify_ext=(),
         exclude=None, include_roots=(), key=None, extra_ext=None, log=print):
    folder = os.path.abspath(folder)
    if not os.path.isdir(folder):
        raise FileNotFoundError(folder)
    prefix = (prefix or read_prefix(folder)).strip().strip("\\/").replace("/", "\\")
    exclude = DEFAULT_EXCLUDE if exclude is None else exclude
    rapify_ext = {e.lower().lstrip(".") for e in rapify_ext}
    roots = list(include_roots) + [os.path.dirname(folder)]
    if out_path is None:
        out_path = folder.rstrip("/") + ".pbo"
    elif os.path.isdir(out_path) or not out_path.lower().endswith(".pbo"):
        out_path = os.path.join(out_path, os.path.basename(folder) + ".pbo")

    pbo = PBO()
    pbo.ext["prefix"] = prefix
    for k, v in (extra_ext or {}).items():
        pbo.ext[k] = v
    entries = []
    skipped = 0
    for root, dirs, files in os.walk(folder):
        dirs.sort()
        for fn in sorted(files):
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, folder).replace(os.sep, "/")
            if _matches(rel, exclude):
                skipped += 1
                continue
            entries.append((rel, full))
    names = {rel.lower() for rel, _ in entries}
    files = []
    for rel, full in entries:
        with open(full, "rb") as f:
            blob = f.read()
        ts = int(os.path.getmtime(full))
        name = rel
        low = rel.lower()
        is_cfg = low.rsplit("/", 1)[-1] == "config.cpp"
        ext = low.rsplit(".", 1)[-1] if "." in low else ""
        if (binarize_config and is_cfg) or (ext in rapify_ext and not blob.startswith(b"\0raP")):
            target = rel[:-4] + ".bin" if is_cfg else rel
            if is_cfg and target.lower() in names:
                log("  ! %s and config.bin both exist; packing config.cpp as text" % rel)
            else:
                try:
                    blob = rapify_file(full, roots)
                    name = target
                    log("  rapified %s -> %s" % (rel, name))
                except ConfigError as e:
                    log("  ! could not binarize %s (%s); packing it as text" % (rel, e))
        files.append((name.replace("/", "\\"), blob, ts))
    files.sort(key=lambda x: x[0].lower())
    pbo.files = files
    data = pbo.to_bytes()
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "wb") as f:
        f.write(data)
    log("Packed %d files (%d excluded) into %s  [prefix %s, %.1f KB]"
        % (len(files), skipped, out_path, prefix, len(data) / 1024))
    for name, _, _ in files:
        if name.lower().endswith(".p3d"):
            log("  note: models are packed as-is (not binarized)")
            break
    if key is not None:
        sig = sign_pbo(out_path, key)
        log("Signed: " + sig)
    return out_path


def unpack(pbo_path, out_dir=None, log=print):
    pbo = PBO.read(pbo_path)
    if out_dir is None:
        out_dir = os.path.splitext(pbo_path)[0]
    os.makedirs(out_dir, exist_ok=True)
    for name, blob, ts in pbo.files:
        rel = name.replace("\\", "/")
        dest = os.path.normpath(os.path.join(out_dir, rel))
        if not dest.startswith(os.path.abspath(out_dir)) and not os.path.abspath(dest).startswith(os.path.abspath(out_dir)):
            log("  ! skipping unsafe path " + name)
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(blob)
        if ts:
            try:
                os.utime(dest, (ts, ts))
            except OSError:
                pass
    if pbo.ext.get("prefix"):
        with open(os.path.join(out_dir, "$PBOPREFIX$"), "w") as f:
            f.write(pbo.ext["prefix"] + "\n")
    log("Unpacked %d files to %s  [prefix %s]" % (len(pbo.files), out_dir, pbo.ext.get("prefix", "")))
    return out_dir


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

CONF_PATH = os.path.join(os.path.expanduser("~"), ".config", "dzpbo.json")


def run_gui():
    try:
        import tkinter as tk
        from tkinter import ttk, filedialog, messagebox
    except ImportError:
        sys.exit("tkinter is missing. Install it with:  sudo apt install python3-tk")
    import threading
    import queue

    conf = {}
    try:
        with open(CONF_PATH) as f:
            conf = json.load(f)
    except (OSError, ValueError):
        pass

    root = tk.Tk()
    root.title("dzpbo  -  PBO builder")
    root.minsize(720, 560)
    pad = {"padx": 6, "pady": 3}
    v = {k: tk.StringVar(value=conf.get(k, d)) for k, d in (
        ("source", ""), ("dest", ""), ("prefix", ""), ("root", ""), ("key", ""),
        ("exclude", ";".join(DEFAULT_EXCLUDE)), ("rapify_ext", ""))}
    b = {k: tk.BooleanVar(value=conf.get(k, d)) for k, d in (("binarize", True), ("sign", False))}

    frm = ttk.Frame(root, padding=8)
    frm.pack(fill="both", expand=True)
    frm.columnconfigure(1, weight=1)

    def row(r, label, var, browse=None, tip=""):
        ttk.Label(frm, text=label).grid(row=r, column=0, sticky="w", **pad)
        ttk.Entry(frm, textvariable=var).grid(row=r, column=1, sticky="ew", **pad)
        if browse:
            ttk.Button(frm, text="...", width=3, command=browse).grid(row=r, column=2, **pad)
        if tip:
            ttk.Label(frm, text=tip, foreground="#888").grid(row=r + 1, column=1, sticky="w", padx=6)

    def pick_dir(var, then=None):
        def f():
            d = filedialog.askdirectory(initialdir=var.get() or os.path.expanduser("~"))
            if d:
                var.set(d)
                if then:
                    then()
        return f

    def pick_file(var, types):
        def f():
            p = filedialog.askopenfilename(initialdir=os.path.dirname(var.get()) or os.path.expanduser("~"),
                                           filetypes=types)
            if p:
                var.set(p)
        return f

    def auto_prefix():
        if v["source"].get():
            v["prefix"].set(read_prefix(v["source"].get()))

    row(0, "Addon source folder", v["source"], pick_dir(v["source"], auto_prefix))
    row(1, "Output folder", v["dest"], pick_dir(v["dest"]), "Empty = next to the source folder")
    row(3, "Addon prefix", v["prefix"], None, "From $PBOPREFIX$ if present, else the folder name")
    row(5, "Project root (P: drive)", v["root"], pick_dir(v["root"]), "Where #include \"\\DZ\\...\" paths are looked up")
    ttk.Checkbutton(frm, text="Binarize config.cpp -> config.bin", variable=b["binarize"]).grid(
        row=7, column=1, sticky="w", **pad)
    row(8, "Also rapify extensions", v["rapify_ext"], None, "e.g. rvmat;bisurf  (empty = only config.cpp)")
    ttk.Checkbutton(frm, text="Sign PBO", variable=b["sign"]).grid(row=10, column=1, sticky="w", **pad)
    row(11, "Private key", v["key"], pick_file(v["key"], [("BI private key", "*.biprivatekey")]))

    def make_key():
        d = filedialog.askdirectory(title="Where to save the new key pair")
        if not d:
            return
        name = tk.simpledialog.askstring("Key name", "Key name (e.g. your mod or tag):", parent=root)
        if not name:
            return
        k = BIKey.generate(name)
        with open(os.path.join(d, name + ".biprivatekey"), "wb") as f:
            f.write(k.private_bytes())
        with open(os.path.join(d, name + ".bikey"), "wb") as f:
            f.write(k.bikey_bytes())
        v["key"].set(os.path.join(d, name + ".biprivatekey"))
        b["sign"].set(True)
        log("Created %s.biprivatekey (keep private) and %s.bikey (give to servers) in %s" % (name, name, d))

    import tkinter.simpledialog  # noqa: F401
    ttk.Button(frm, text="New key...", command=make_key).grid(row=12, column=1, sticky="w", **pad)
    ttk.Label(frm, text="Exclude patterns").grid(row=13, column=0, sticky="nw", **pad)
    ttk.Entry(frm, textvariable=v["exclude"]).grid(row=13, column=1, columnspan=2, sticky="ew", **pad)

    btns = ttk.Frame(frm)
    btns.grid(row=14, column=0, columnspan=3, sticky="ew", pady=8)
    logbox = tk.Text(frm, height=14, wrap="word", bg="#1e1e1e", fg="#ddd", insertbackground="#ddd")
    logbox.grid(row=15, column=0, columnspan=3, sticky="nsew", **pad)
    frm.rowconfigure(15, weight=1)
    q = queue.Queue()

    def log(msg):
        q.put(str(msg))

    def pump():
        while not q.empty():
            logbox.insert("end", q.get() + "\n")
            logbox.see("end")
        root.after(100, pump)

    def save_conf():
        os.makedirs(os.path.dirname(CONF_PATH), exist_ok=True)
        data = {k: x.get() for k, x in v.items()}
        data.update({k: x.get() for k, x in b.items()})
        with open(CONF_PATH, "w") as f:
            json.dump(data, f, indent=1)

    def do_pack():
        save_conf()
        src = v["source"].get()
        if not src:
            messagebox.showerror("dzpbo", "Choose the addon source folder")
            return

        def work():
            try:
                key = BIKey.read(v["key"].get()) if b["sign"].get() else None
                if key is not None and key.d is None:
                    raise ValueError("That key is a .bikey (public). Signing needs the .biprivatekey")
                pack(src, v["dest"].get() or None, v["prefix"].get() or None, b["binarize"].get(),
                     [e for e in re.split(r"[;,\s]+", v["rapify_ext"].get()) if e],
                     [e for e in v["exclude"].get().split(";") if e.strip()],
                     [v["root"].get()] if v["root"].get() else [], key, log=log)
                log("Done.\n")
            except Exception as e:  # noqa: BLE001
                log("ERROR: %s\n" % e)

        threading.Thread(target=work, daemon=True).start()

    def do_unpack():
        p = filedialog.askopenfilename(filetypes=[("PBO", "*.pbo")])
        if not p:
            return
        d = filedialog.askdirectory(title="Unpack into (cancel = next to the PBO)")
        threading.Thread(target=lambda: _safe(lambda: unpack(p, os.path.join(d, os.path.splitext(
            os.path.basename(p))[0]) if d else None, log=log), log), daemon=True).start()

    ttk.Button(btns, text="Pack", command=do_pack).pack(side="left", padx=4)
    ttk.Button(btns, text="Unpack PBO...", command=do_unpack).pack(side="left", padx=4)
    ttk.Button(btns, text="Clear log", command=lambda: logbox.delete("1.0", "end")).pack(side="right", padx=4)
    pump()
    root.protocol("WM_DELETE_WINDOW", lambda: (save_conf(), root.destroy()))
    root.mainloop()


def install_shortcut():
    """Add a menu entry (Linux Mint / any freedesktop menu) that opens the window."""
    exe = os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__)
    apps = os.path.join(os.path.expanduser("~"), ".local", "share", "applications")
    os.makedirs(apps, exist_ok=True)
    path = os.path.join(apps, "dzpbo.desktop")
    with open(path, "w") as f:
        f.write("[Desktop Entry]\nType=Application\nName=dzpbo PBO Builder\n"
                "Comment=Pack, binarize and sign DayZ PBOs\nExec=\"%s\" gui\n"
                "Icon=package-x-generic\nTerminal=false\nCategories=Development;\n" % exe)
    os.chmod(path, 0o755)
    print("Added to the menu (%s). If you move dzpbo, run this again." % path)


def _safe(fn, log):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        log("ERROR: %s" % e)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(prog="dzpbo", description="PBO tool for DayZ modding on Linux")
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("pack", help="pack a folder into a .pbo")
    p.add_argument("folder")
    p.add_argument("-o", "--out", help="output .pbo file or folder")
    p.add_argument("-p", "--prefix", help="addon prefix (default: $PBOPREFIX$ or folder name)")
    p.add_argument("--no-binarize", action="store_true", help="keep config.cpp as text")
    p.add_argument("--rapify", default="", help="extra extensions to rapify, e.g. rvmat,bisurf")
    p.add_argument("-r", "--root", action="append", default=[], help="project root for #include (P: drive)")
    p.add_argument("-x", "--exclude", action="append", help="exclude pattern (replaces defaults)")
    p.add_argument("--also-exclude", action="append", default=[], help="exclude pattern (added to defaults)")
    p.add_argument("-k", "--key", help=".biprivatekey to sign with")

    p = sub.add_parser("unpack", help="unpack a .pbo")
    p.add_argument("pbo")
    p.add_argument("-o", "--out")
    p = sub.add_parser("list", help="list files in a .pbo")
    p.add_argument("pbo")
    p = sub.add_parser("rapify", help="config.cpp -> config.bin")
    p.add_argument("src")
    p.add_argument("-o", "--out")
    p.add_argument("-r", "--root", action="append", default=[])
    p = sub.add_parser("derap", help="config.bin -> config.cpp")
    p.add_argument("src")
    p.add_argument("-o", "--out")
    p = sub.add_parser("keygen", help="create name.biprivatekey and name.bikey")
    p.add_argument("name")
    p.add_argument("-o", "--out", default=".")
    p = sub.add_parser("sign", help="sign a .pbo")
    p.add_argument("pbo")
    p.add_argument("key")
    p = sub.add_parser("verify", help="check a .pbo's signature")
    p.add_argument("pbo")
    p.add_argument("bikey")
    p.add_argument("--bisign")
    sub.add_parser("gui", help="open the window")
    sub.add_parser("install-shortcut", help="add dzpbo to the desktop menu")

    a = ap.parse_args(argv)
    try:
        if a.cmd in (None, "gui"):
            run_gui()
        elif a.cmd == "install-shortcut":
            install_shortcut()
        elif a.cmd == "pack":
            excl = a.exclude if a.exclude else list(DEFAULT_EXCLUDE)
            excl += a.also_exclude
            key = BIKey.read(a.key) if a.key else None
            if key is not None and key.d is None:
                sys.exit("Signing needs the .biprivatekey, not the .bikey")
            pack(a.folder, a.out, a.prefix, not a.no_binarize,
                 [e for e in re.split(r"[;,\s]+", a.rapify) if e], excl, a.root, key)
        elif a.cmd == "unpack":
            unpack(a.pbo, a.out)
        elif a.cmd == "list":
            pb = PBO.read(a.pbo)
            for k, val in pb.ext.items():
                print("%s = %s" % (k, val))
            for name, blob, ts in pb.files:
                print("%10d  %s  %s" % (len(blob), time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)), name))
            print("%d files" % len(pb.files))
        elif a.cmd == "rapify":
            data = rapify_file(a.src, a.root + [os.path.dirname(os.path.abspath(a.src))])
            out = a.out or os.path.splitext(a.src)[0] + ".bin"
            with open(out, "wb") as f:
                f.write(data)
            print("Wrote", out)
        elif a.cmd == "derap":
            with open(a.src, "rb") as f:
                text = entries_to_text(derapify(f.read()))
            if a.out:
                with open(a.out, "w") as f:
                    f.write(text + "\n")
                print("Wrote", a.out)
            else:
                print(text)
        elif a.cmd == "keygen":
            k = BIKey.generate(a.name)
            os.makedirs(a.out, exist_ok=True)
            for ext, data in ((".biprivatekey", k.private_bytes()), (".bikey", k.bikey_bytes())):
                path = os.path.join(a.out, a.name + ext)
                with open(path, "wb") as f:
                    f.write(data)
                print("Wrote", path)
            print("Keep the .biprivatekey private. Servers need the .bikey in their keys folder.")
        elif a.cmd == "sign":
            k = BIKey.read(a.key)
            if k.d is None:
                sys.exit("Signing needs the .biprivatekey, not the .bikey")
            print("Wrote", sign_pbo(a.pbo, k))
        elif a.cmd == "verify":
            k = BIKey.read(a.bikey)
            sig = a.bisign or "%s.%s.bisign" % (a.pbo, k.name)
            ok, msg = verify_pbo(a.pbo, sig, k)
            print(msg)
            sys.exit(0 if ok else 1)
    except (ConfigError, ValueError, FileNotFoundError, OSError) as e:
        sys.exit("ERROR: %s" % e)


if __name__ == "__main__":
    main()
