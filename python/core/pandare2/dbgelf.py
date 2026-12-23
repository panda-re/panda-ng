'''
What panda.dbg reads from ELF files and images: symbols, build ids, call frame information (how to
unwind a function's frame) and line tables. Standard library only; everything is read at first use.

An Elf is over a file's bytes, or over an image in guest memory (no sections there: what its program
headers lead to, the dynamic symbols and .eh_frame). Addresses here are the file's own (link-time) ones.
'''
import bisect
import functools
import mmap
import os
import struct
import zlib
from collections import namedtuple

Sym = namedtuple("Sym", "addr size name thumb", defaults=(False,))
Segment = namedtuple("Segment", "type flags offset vaddr filesz memsz")
Section = namedtuple("Section", "name type flags addr offset size link entsize")

PT_LOAD, PT_DYNAMIC, PT_NOTE, PT_EH_FRAME = 1, 2, 4, 0x6474e550
_MAX_ENTRY = 1 << 20        # one FDE
_MAX_CIE = 1 << 12
_MAX_NAME = 1 << 16


class Bad(ValueError):
    '''Not ELF, or data that does not make sense.'''


# What reading damaged data can raise: numbers of the wrong kind or size, tables that end too soon
_DAMAGE = (struct.error, zlib.error, LookupError, ArithmeticError, TypeError, ValueError, MemoryError,
           RecursionError)


def _guarded(fn):
    '''Data that is damaged, or a guest's to choose, raises Bad and nothing else.'''
    @functools.wraps(fn)
    def guarded(*args):
        try:
            return fn(*args)
        except Bad:
            raise
        except _DAMAGE as e:
            raise Bad(f"damaged: {type(e).__name__}: {e}") from None
    return guarded


class Elf:
    def __init__(self, read=None, data=None, path=None):
        '''read(vaddr, n) -> up to n bytes, for an image in memory; or data, the file's bytes. For an
        image, the first bytes of the file are at the address `read` calls 0 (see image()).'''
        self.path, self._data, self._read = path, data, read
        head = self._head(0, 64)
        if len(head) < 52 or head[:4] != b"\x7fELF" or head[4] not in (1, 2) or head[5] not in (1, 2):
            raise Bad("not an ELF file")
        self.is64, self.order = head[4] == 2, "<" if head[5] == 1 else ">"
        self.word = 8 if self.is64 else 4
        form = self.order + ("HHIQQQIHHHHHH" if self.is64 else "HHIIIIIHHHHHH")
        if len(head) < 16 + struct.calcsize(form):
            raise Bad("not an ELF file")
        (self.type, self.machine, _, self.entry, phoff, self._shoff, _, _, phentsize, phnum,
         self._shentsize, self._shnum, self._shstrndx) = struct.unpack_from(form, head, 16)
        raw = self._head(phoff, phentsize * phnum)
        if phentsize != (56 if self.is64 else 32) and phnum or len(raw) < phentsize * phnum:
            raise Bad("no program headers")
        self.segments = []
        for at in range(0, len(raw), phentsize or 1):
            if self.is64:
                t, fl, off, va, _, fs, ms, _ = struct.unpack_from(self.order + "IIQQQQQQ", raw, at)
            else:
                t, off, va, _, fs, ms, fl, _ = struct.unpack_from(self.order + "8I", raw, at)
            self.segments.append(Segment(t, fl, off, va, fs, ms))
        self.loads = [s for s in self.segments if s.type == PT_LOAD]
        self.partial = None         # what of an image is not in memory
        self._sections = self._symbols = self._cfi = self._lines = None

    @classmethod
    def open(cls, path):
        with open(path, "rb") as f:
            if not os.fstat(f.fileno()).st_size:
                raise Bad("empty file")
            return cls(data=mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ), path=path)

    @classmethod
    def image(cls, read, base):
        '''The ELF image whose first byte the guest has at base: read(address, n).'''
        elf = cls(read=lambda at, n: read(base + at, n))
        first = min((s for s in elf.loads if s.offset < 4096), key=lambda s: s.offset, default=None)
        if first is None:
            raise Bad("its header is in no segment")
        bias = base - (first.vaddr - first.offset)
        elf._read = lambda va, n: read(va + bias, n)
        elf.bias = bias
        return elf

    def _head(self, at, n):
        if self._data is not None:
            return self._data[at:at + n]
        return self._read(at, n)

    def read(self, vaddr, n):
        '''Up to n bytes at a link-time address.'''
        if self._data is None:
            return self._read(vaddr, n)
        for s in self.loads:
            if s.vaddr <= vaddr < s.vaddr + s.filesz:
                at = vaddr - s.vaddr
                return self._data[s.offset + at:s.offset + min(at + n, s.filesz)]
        return b""

    # ---- sections (files only)
    @property
    @_guarded
    def sections(self):
        if self._sections is None:
            self._sections = {}
            if self._data is not None and self._shoff and self._shentsize == (64 if self.is64 else 40):
                form = self.order + ("IIQQQQIIQQ" if self.is64 else "10I")
                size = struct.calcsize(form)
                count, names = self._shnum, self._shstrndx
                first = self._data[self._shoff:self._shoff + size]
                if len(first) == size and (not count or names == 0xffff):
                    f = struct.unpack(form, first)
                    count, names = count or f[5], f[6] if names == 0xffff else names
                raw = self._data[self._shoff:self._shoff + size * count]
                rows = list(struct.iter_unpack(form, raw[:len(raw) // size * size]))
                if names < len(rows):
                    strings = self._data[rows[names][4]:rows[names][4] + rows[names][5]]
                    for n, t, fl, addr, off, sz, link, _, _, ent in rows:
                        name = _string(strings, n)
                        self._sections.setdefault(name, Section(name, t, fl, addr, off, sz, link, ent))
                self._by_index = rows
        return self._sections

    @_guarded
    def section(self, name):
        '''A section's contents, uncompressed; b"" where there is none.'''
        s = self.sections.get(name)
        if s is None or s.type == 8:                    # SHT_NOBITS: in the other half of a split file
            return b""
        data = self._data[s.offset:s.offset + s.size]
        if s.flags & 0x800:                             # SHF_COMPRESSED
            form = self.order + ("IIQQ" if self.is64 else "III")
            head = struct.unpack_from(form, data)
            body = data[struct.calcsize(form):]
            size = head[2 if self.is64 else 1]
            if size > 200 * len(body) + (1 << 20):
                raise Bad(f"{name}: {len(body)} compressed bytes can't be {size}")
            if head[0] == 1:
                return zlib.decompressobj().decompress(body, size) if size else b""
            try:
                from compression import zstd            # Python 3.14
            except ImportError:
                raise Bad(f"{self.path}: {name} is compressed with zstd, which this Python lacks") from None
            try:
                return zstd.ZstdDecompressor().decompress(body, size)
            except zstd.ZstdError as e:
                raise Bad(f"{name}: {e}") from None
        return data

    @property
    def has_debug_info(self):
        s = self.sections.get(".debug_line")
        return s is not None and s.type != 8 and s.size > 0

    @property
    @_guarded
    def build_id(self):
        '''The build id in hex, or None.'''
        notes = [self.read(s.vaddr, min(s.filesz, 65536)) for s in
                 [s for s in self.segments if s.type == PT_NOTE][:16]]
        if self._data is not None:
            notes += [self._data[s.offset:s.offset + s.size] for s in self.sections.values()
                      if s.name == ".note.gnu.build-id" and s.type == 7]
        for n in notes:
            if (found := note_build_id(n, self.order)):
                return found
        return None

    @property
    @_guarded
    def debug_link(self):
        '''(file name, CRC) of .gnu_debuglink, or None.'''
        data = self.section(".gnu_debuglink")
        end = data.find(b"\0")
        at = (end + 4) & ~3
        if end <= 0 or len(data) < at + 4:
            return None
        return os.fsdecode(data[:end]), struct.unpack_from(self.order + "I", data, at)[0]

    # ---- symbols
    @property
    @_guarded
    def symbols(self):
        '''The SymbolTable: .symtab's, else the dynamic one's (complete is False then).'''
        if self._symbols is None:
            self._symbols = self._file_symbols() if self._data is not None else self._memory_symbols()
        return self._symbols

    def _file_symbols(self):
        for name, complete in ((".symtab", True), (".dynsym", False)):
            s = self.sections.get(name)
            if s is not None and s.type != 8 and s.size and s.link < len(self._by_index):
                link = self._by_index[s.link]
                rows, thumb = self._parse_symbols(self.section(name),
                                                  self._data[link[4]:link[4] + link[5]])
                return SymbolTable(rows, complete, thumb)
        return SymbolTable([], False)

    def dynamic(self):
        '''{tag: value} of the dynamic section.'''
        out = {}
        s = next((s for s in self.segments if s.type == PT_DYNAMIC), None)
        if s is not None:
            size = 2 * self.word
            raw = self.read(s.vaddr, min(s.memsz, 4096))
            for tag, value in struct.iter_unpack(self.order + ("qQ" if self.is64 else "iI"),
                                                 raw[:len(raw) // size * size]):
                if tag == 0:
                    break
                out.setdefault(tag, value)
        return out

    def _memory_symbols(self):
        d = self.dynamic()
        if not d and any(s.type == PT_DYNAMIC for s in self.segments):
            self.partial = "its dynamic symbols are not in guest memory"
        table, strings, size = d.get(6), d.get(5), d.get(10, 0)
        if table is None or strings is None or not 0 < size < 1 << 26:
            return SymbolTable([], False)

        # ld.so relocates these in place on some architectures
        def own(a):
            return a - self.bias if self.bias and a >= self.bias else a
        entry = 24 if self.is64 else 16
        table, strings = own(table), own(strings)
        count = self._dynamic_count(d, own)
        if count is None:                       # the string table follows it, as linkers put it
            count = (strings - table) // entry if strings > table else 0
        count = min(max(count, 0), 1 << 20)
        # a page that isn't there leaves out its symbols, not those after it
        data = self._sparse(table, count * entry)
        rows, thumb = self._parse_symbols(data, self._sparse(strings, size))
        return SymbolTable(rows, False, thumb)

    def _dynamic_count(self, d, own):
        if 4 in d:                                              # DT_HASH
            raw = self.read(own(d[4]), 8)
            return struct.unpack(self.order + "II", raw)[1] if len(raw) == 8 else None
        if 0x6ffffef5 not in d:                                 # DT_GNU_HASH
            return None
        at = own(d[0x6ffffef5])
        raw = self.read(at, 16)
        if len(raw) < 16:
            return None
        buckets, first, bloom, _ = struct.unpack(self.order + "4I", raw)
        at += 16 + bloom * self.word
        raw = self.read(at, 4 * min(buckets, 1 << 18))
        if len(raw) < 4 * buckets:
            return None
        last = max(struct.unpack(f"{self.order}{buckets}I", raw), default=0)
        if last < first:
            return first
        at += 4 * buckets + 4 * (last - first)
        while last < 1 << 20:                                   # to the end of the last chain
            raw = self.read(at, 4096 - at % 4096 & ~3 or 4096)
            for value, in struct.iter_unpack(self.order + "I", raw[:len(raw) & ~3]):
                last += 1
                if value & 1:
                    return last
            if len(raw) < 4:
                return None
            at += len(raw) & ~3
        return None

    def _sparse(self, vaddr, n):
        out = bytearray(n)
        for at in range(0, n, 4096):
            piece = self.read(vaddr + at, min(4096, n - at))
            out[at:at + len(piece)] = piece
            if len(piece) < min(4096, n - at):                  # the next page of guest memory
                skip = -(vaddr + at) % 4096
                if 0 < skip < n - at and len(piece) <= skip:
                    piece = self.read(vaddr + at + skip, min(4096 - skip, n - at - skip))
                    out[at + skip:at + skip + len(piece)] = piece
        return bytes(out)

    def _parse_symbols(self, data, strings):
        '''(rows, Thumb functions' addresses) for a SymbolTable.'''
        out, thumb = [], set()
        room = 4 * len(strings) + _MAX_NAME         # long names have their own bytes, mostly
        size = 24 if self.is64 else 16
        for row in struct.iter_unpack(self.order + ("IBBHQQ" if self.is64 else "IIIBBH"),
                                      data[:len(data) // size * size]):
            if self.is64:
                name, info, _, shndx, value, sz = row
            else:
                name, value, sz, info, _, shndx = row
            kind = info & 15
            if not shndx or shndx == 0xfff1 or kind not in (0, 1, 2, 10) or not name:
                continue
            text = _string(strings, name)
            if len(text) > 64 or not text and strings[name:name + 1] > b"\0":     # one without an end
                room -= len(text) or _MAX_NAME
            if room < 0:
                raise Bad("its symbols' names overlap")
            if not text or text[0] == "$" and (len(text) == 2 or text[2:3] == "."):     # mapping symbols
                continue
            if self.machine == 40 and kind == 2 and value & 1:
                value -= 1
                thumb.add(value)
            # of several at one address: functions, then sized, then global ones
            rank = (kind in (2, 10)) * 4 + (sz > 0) * 2 + (info >> 4 != 0)
            out.append((value, rank, sz, text))
        return out, thumb

    # ---- unwinding
    @property
    def cfi(self):
        if self._cfi is None:
            self._cfi = Cfi(self)
        return self._cfi

    @property
    def lines(self):
        if self._lines is None:
            self._lines = Lines(self)
        return self._lines


class SymbolTable:
    '''Symbols by address and by name. rows: (address, rank, size, name).

    complete: every function is in it, so that one without a size ends where the next begins. In a
    table that is not (the dynamic symbols), only the addresses that a symbol's size covers are its.'''

    def __init__(self, rows, complete, thumb=()):
        rows = sorted(rows)
        self.complete = complete
        self._thumb = thumb         # the addresses of Thumb functions, which are even here
        self.rows = rows
        self._addrs = [r[0] for r in rows]
        self._names = None

    def __len__(self):
        return len(self.rows)

    def at(self, addr):
        '''The Sym that holds an address, or None.'''
        i = bisect.bisect_right(self._addrs, addr)
        end = self._addrs[i] if i < len(self._addrs) else None
        for k in range(i - 1, max(-1, i - 17), -1):
            start, rank, size, name = self.rows[k]
            if size:
                if addr < start + size:
                    return Sym(start, size, name, start in self._thumb)
            elif self.complete and start == self._addrs[i - 1] and end is not None and \
                    not any(r[2] and r[0] == start for r in self.rows[max(0, k - 16):k]):
                return Sym(start, end - start, name, start in self._thumb)
        return None

    def named(self, name):
        '''Every Sym of this name.'''
        if self._names is None:
            self._names = {}
            for i, r in enumerate(self.rows):
                self._names.setdefault(r[3], []).append(i)
        out = {}
        for i in self._names.get(name, ()):
            start, _, size, name = self.rows[i]
            out.setdefault(start, Sym(start, size, name, start in self._thumb))
        return list(out.values())


def note_build_id(data, order="<"):
    '''The GNU build id in a run of notes, in hex, or None.'''
    at = 0
    while at + 12 <= len(data):
        n, d, kind = struct.unpack_from(order + "3I", data, at)
        name = at + 12
        desc = name + (n + 3 & ~3)
        if kind == 3 and data[name:name + n] == b"GNU\0" and 0 < d <= 64 and desc + d <= len(data):
            return data[desc:desc + d].hex()
        at = desc + (d + 3 & ~3)
    return None


def _string(data, at):
    end = data.find(b"\0", at, at + _MAX_NAME)
    return data[at:end].decode("utf-8", "replace") if end >= 0 else ""


class Reader:
    '''A cursor on bytes, for DWARF's forms.'''

    def __init__(self, data, at=0, order="<", word=8):
        self.data, self.at, self.order, self.word = data, at, order, word

    def u(self, size):
        raw = self.data[self.at:self.at + size]
        if len(raw) < size:
            raise Bad("truncated")
        self.at += size
        return int.from_bytes(raw, "little" if self.order == "<" else "big")

    def s(self, size):
        v = self.u(size)
        return v - (1 << 8 * size) if v >> 8 * size - 1 else v

    def uleb(self):
        out = shift = 0
        while True:
            b = self.u(1)
            out |= (b & 127) << shift
            shift += 7
            if b < 128:
                return out
            if shift > 700:
                raise Bad("a number does not end")

    def sleb(self):
        out = shift = 0
        while True:
            b = self.u(1)
            out |= (b & 127) << shift
            shift += 7
            if b < 128:
                return out - (1 << shift) if b & 64 else out
            if shift > 700:
                raise Bad("a number does not end")

    def take(self, n):
        raw = self.data[self.at:self.at + n]
        if len(raw) < n:
            raise Bad("truncated")
        self.at += n
        return raw

    def string(self):
        end = self.data.find(b"\0", self.at)
        if end < 0:
            raise Bad("truncated")
        raw = self.data[self.at:end]
        self.at = end + 1
        return raw.decode("utf-8", "replace")

    def length(self):
        '''An initial length: (length, the size of offsets).'''
        n = self.u(4)
        return (self.u(8), 8) if n == 0xffffffff else (n, 4)


# ---- call frame information

Cie = namedtuple("Cie", "code_align data_align ra fde_enc signal insns")
# How to find the caller at an address: cfa is ("reg", register, offset) or ("expr", bytes); rules
# {register: (kind, value)}; ra the return address's register
Row = namedtuple("Row", "cfa rules ra signal signed_ra start end")


class Cfi:
    '''.eh_frame, through its sorted table where there is one, and .debug_frame.'''

    def __init__(self, elf):
        self.elf = elf
        self._cies = {}
        self._table = None          # .eh_frame_hdr: (address, count)
        self._scanned = None        # else sorted [(start, end, source, offset of the FDE)]
        for s in [s for s in elf.segments if s.type == PT_EH_FRAME][:1]:
            self._table = self._header(s.vaddr)

    def _header(self, at):
        raw = self.elf.read(at, 32)
        if len(raw) < 12 or raw[0] != 1 or raw[2] != 0x03 or raw[3] != 0x3b:
            return None                         # not the form that linkers write
        r = Reader(raw, 4, self.elf.order, self.elf.word)
        self._pointer(r, raw[1], at + 4, at)
        return at, at + r.at + 4, r.u(4)

    @_guarded
    def row(self, addr):
        '''The Row for an address, or None where nothing covers it.'''
        found = self._find(addr)
        if found is None:
            return None
        cie, start, end, insns = found
        return self._run(cie, start, end, insns, addr)

    def _find(self, addr):
        if self._table is not None:
            try:
                fde = self._search(addr)
                if fde is not None:
                    entry = self._entry(lambda at, n: self.elf.read(at, n), fde, True)
                    if entry is not None and entry[1] <= addr < entry[2]:
                        return entry
            except Bad:                         # e.g. a page that isn't there: the caller has
                pass                            # other sources
        if self._scanned is None:
            self._scanned = self._scan()
        i = bisect.bisect_right(self._scanned, (addr, 1 << 64)) - 1
        if i >= 0 and addr < self._scanned[i][1]:
            return self._scanned[i][2]
        return None

    def _search(self, addr):
        base, first, count = self._table
        read, order = self.elf.read, "little" if self.elf.order == "<" else "big"

        def start(i):
            raw = read(first + 8 * i, 8)
            if len(raw) < 8:
                raise Bad("unreadable")
            return base + int.from_bytes(raw[:4], order, signed=True), \
                base + int.from_bytes(raw[4:], order, signed=True)
        lo, hi = 0, count
        while lo < hi:
            mid = (lo + hi) // 2
            if start(mid)[0] <= addr:
                lo = mid + 1
            else:
                hi = mid
        return start(lo - 1)[1] if lo else None

    def _scan(self):
        out = []
        for name, eh in ((".eh_frame", True), (".debug_frame", False)):
            if eh and self._table is not None:
                continue
            data = self.elf.section(name) if self.elf._data is not None else b""
            base = self.elf.sections[name].addr if data and eh else 0
            at = 0
            while at + 4 <= len(data):
                r = Reader(data, at, self.elf.order, self.elf.word)
                size, _ = r.length()
                if not size:
                    at = r.at
                    continue
                try:
                    entry = self._entry(lambda a, n: data[a - base:a - base + n], base + at, eh)
                    if entry is not None and entry[2] > entry[1]:
                        out.append((entry[1], entry[2], entry))
                except _DAMAGE:
                    pass
                at = r.at + size
        out.sort(key=lambda e: e[:2])
        return out

    def _entry(self, read, at, eh):
        '''(Cie, start, end, instructions) of the FDE at an address; None for a CIE.'''
        raw = read(at, 12)
        r = Reader(raw, 0, self.elf.order, self.elf.word)
        size, offset = r.length()
        if not 0 < size < _MAX_ENTRY:
            raise Bad("bad frame entry")
        body = read(at + r.at, size)
        where = at + r.at
        r = Reader(body, 0, self.elf.order, self.elf.word)
        number = r.u(4 if eh else offset)
        if number == (0 if eh else (1 << 8 * offset) - 1):
            return None
        cie = self._cie(read, where - number if eh else number, eh)
        start = self._pointer(r, cie.fde_enc, where + r.at, None)
        count = self._pointer(r, cie.fde_enc & 15, None, None)
        if eh and cie.insns[1]:                         # "z": the augmentation's size
            r.take(r.uleb())
        return cie, start, start + count, body[r.at:]

    def _cie(self, read, at, eh):
        key = at, eh
        if key in self._cies:
            if self._cies[key] is None:
                raise Bad("bad frame entry")
            return self._cies[key]
        self._cies[key] = None                  # until it is read: many entries can lead to a bad one
        r = Reader(read(at, 12), 0, self.elf.order, self.elf.word)
        size, offset = r.length()
        if not 0 < size < _MAX_CIE:
            raise Bad("bad frame entry")
        where = at + r.at
        r = Reader(read(where, size), 0, self.elf.order, self.elf.word)
        if r.u(4 if eh else offset) != (0 if eh else (1 << 8 * offset) - 1):
            raise Bad("not a CIE")
        version, aug = r.u(1), r.string()
        if version == 4:
            r.take(2)
        code, data = r.uleb(), r.sleb()
        ra = r.u(1) if version == 1 else r.uleb()
        enc, signal = 0, False
        if aug.startswith("z"):
            end = r.uleb() + r.at
            for c in aug[1:]:
                if c == "R":
                    enc = r.u(1)
                elif c == "P":
                    e = r.u(1)
                    self._pointer(r, e & 0x7f, where + r.at, None)
                elif c == "L":
                    r.u(1)
                elif c == "S":
                    signal = True
            r.at = end
        elif aug:
            raise Bad(f"augmentation {aug!r}")
        cie = self._cies[key] = Cie(code, data, ra, enc, signal, (r.data[r.at:], aug.startswith("z")))
        return cie

    def _pointer(self, r, enc, here, data):
        '''A pointer in one of .eh_frame's encodings; here is its own address.'''
        if enc == 0xff:
            return 0
        form = enc & 15
        if form == 0:
            v = r.u(r.word)
        elif form == 1:
            v = r.uleb()
        elif form == 9:
            v = r.sleb()
        elif form in (2, 3, 4):
            v = r.u(1 << form - 1)
        elif form in (10, 11, 12):
            v = r.s(1 << form - 9)
        else:
            raise Bad("pointer encoding")
        how = enc & 0x70
        if how == 0x10:
            v += here
        elif how == 0x30 and data is not None:
            v += data
        elif how:
            raise Bad("pointer encoding")
        return v & (1 << 8 * r.word) - 1

    def _run(self, cie, start, end, insns, addr):
        state = [None, {}, False]           # cfa, rules, whether the return address is signed
        self._insns(cie, cie.insns[0], state, 0, None, None)
        first = dict(state[1])
        self._insns(cie, insns, state, start, addr, first)
        if state[0] is None:
            raise Bad("no CFA")
        return Row(state[0], state[1], cie.ra, cie.signal, state[2], start, end)

    def _insns(self, cie, code, state, loc, addr, first):
        r, stack = Reader(code, 0, self.elf.order, self.elf.word), []
        rules = state[1]
        while r.at < len(code):
            op = r.u(1)
            low = op & 63
            if op >> 6 == 1:                                    # advance_loc
                loc += low * cie.code_align
            elif op >> 6 == 2:
                rules[low] = "offset", r.uleb() * cie.data_align
            elif op >> 6 == 3 or op == 6:                       # restore
                reg = low if op >> 6 else r.uleb()
                if first and reg in first:
                    rules[reg] = first[reg]
                else:
                    rules.pop(reg, None)
            elif op == 0:
                pass
            elif op == 1:
                loc = self._pointer(r, cie.fde_enc & 15, None, None)
            elif op in (2, 3, 4):
                loc += r.u(1 << op - 2) * cie.code_align
            elif op == 5:
                reg = r.uleb()
                rules[reg] = "offset", r.uleb() * cie.data_align
            elif op == 7:
                rules[r.uleb()] = "undefined", None
            elif op == 8:
                rules[r.uleb()] = "same", None
            elif op == 9:
                reg = r.uleb()
                rules[reg] = "register", r.uleb()
            elif op == 10:
                if len(stack) > 64 or len(rules) > 512:
                    raise Bad("frame instructions")
                stack.append((state[0], dict(rules), state[2]))
            elif op == 11:
                if not stack:
                    raise Bad("frame instructions")
                state[0], saved, state[2] = stack.pop()
                rules.clear()
                rules.update(saved)
            elif op == 12:
                reg = r.uleb()
                state[0] = "reg", reg, r.uleb()
            elif op in (13, 14, 19):
                if state[0] is None or state[0][0] != "reg":
                    raise Bad("frame instructions")
                _, reg, off = state[0]
                if op == 13:
                    reg = r.uleb()
                else:
                    off = r.uleb() if op == 14 else r.sleb() * cie.data_align
                state[0] = "reg", reg, off
            elif op == 15:
                state[0] = "expr", r.take(r.uleb())
            elif op in (16, 22):
                reg = r.uleb()
                rules[reg] = "expr" if op == 16 else "val_expr", r.take(r.uleb())
            elif op == 17:
                reg = r.uleb()
                rules[reg] = "offset", r.sleb() * cie.data_align
            elif op == 18:
                reg = r.uleb()
                state[0] = "reg", reg, r.sleb() * cie.data_align
            elif op in (20, 21):
                reg = r.uleb()
                rules[reg] = "val_offset", (r.uleb() if op == 20 else r.sleb()) * cie.data_align
            elif op == 0x2d and self.elf.machine == 183:        # AArch64: negate_ra_state
                state[2] = not state[2]
            elif op == 0x2e:                                    # GNU_args_size
                r.uleb()
            else:
                raise Bad(f"frame instruction {op:#x}")
            if addr is not None and loc > addr:
                # what follows is for later addresses: an advance changes nothing itself
                return


def evaluate(expr, regs, load, elf_order="<", word=8, stack=()):
    '''A DWARF expression's value: regs {number: value}, load(address, size) -> int.'''
    r, st, mask = Reader(expr, 0, elf_order, word), list(stack), (1 << 8 * word) - 1

    def signed(v):
        return v - (mask + 1) if v >> 8 * word - 1 else v
    steps = 0
    try:
        while r.at < len(expr):
            steps += 1
            if steps > 1000:
                raise Bad("expression does not end")
            op = r.u(1)
            if op == 0x03:
                st.append(r.u(word))
            elif op == 0x06:
                st.append(load(st.pop(), word))
            elif op in (0x08, 0x0a, 0x0c, 0x0e):
                st.append(r.u(1 << (op - 8) // 2))
            elif op in (0x09, 0x0b, 0x0d, 0x0f):
                st.append(r.s(1 << (op - 9) // 2) & mask)
            elif op == 0x10:
                st.append(r.uleb() & mask)
            elif op == 0x11:
                st.append(r.sleb() & mask)
            elif op == 0x12:
                st.append(st[-1])
            elif op == 0x13:
                st.pop()
            elif op == 0x14:
                st.append(st[-2])
            elif op == 0x15:
                st.append(st[-1 - r.u(1)])
            elif op == 0x16:
                st[-1], st[-2] = st[-2], st[-1]
            elif op == 0x19:
                st.append(abs(signed(st.pop())) & mask)
            elif op == 0x1f:
                st.append(-st.pop() & mask)
            elif op == 0x20:
                st.append(~st.pop() & mask)
            elif op == 0x23:
                st.append(st.pop() + r.uleb() & mask)
            elif op == 0x28:
                n = r.s(2)
                if st.pop():
                    r.at += n
            elif op == 0x2f:
                r.at += r.s(2)
            elif op in _BINARY:
                b, a = st.pop(), st.pop()
                st.append(int(_BINARY[op](a, b, signed)) & mask)
            elif 0x30 <= op < 0x50:
                st.append(op - 0x30)
            elif 0x70 <= op < 0x90:
                st.append(regs[op - 0x70] + r.sleb() & mask)
            elif op == 0x92:
                reg = r.uleb()
                st.append(regs[reg] + r.sleb() & mask)
            elif op == 0x94:
                st.append(load(st.pop(), r.u(1)))
            elif op == 0x96:
                pass
            else:
                raise Bad(f"expression operation {op:#x}")
        return st[-1]
    except IndexError:
        raise Bad("expression stack") from None


_BINARY = {
    0x1a: lambda a, b, s: a & b, 0x1c: lambda a, b, s: a - b, 0x1e: lambda a, b, s: a * b,
    0x21: lambda a, b, s: a | b, 0x22: lambda a, b, s: a + b,
    0x24: lambda a, b, s: a << b if b < 64 else 0, 0x25: lambda a, b, s: a >> b,
    0x26: lambda a, b, s: s(a) >> b, 0x27: lambda a, b, s: a ^ b,
    0x29: lambda a, b, s: a == b, 0x2a: lambda a, b, s: s(a) >= s(b), 0x2b: lambda a, b, s: s(a) > s(b),
    0x2c: lambda a, b, s: s(a) <= s(b), 0x2d: lambda a, b, s: s(a) < s(b), 0x2e: lambda a, b, s: a != b,
}


# ---- line tables

Unit = namedtuple("Unit", "line_offset comp_dir name")


class Lines:
    '''.debug_line, by the compilation units of .debug_info. A unit's table is decoded when an address
    or a file of it is asked for.'''

    def __init__(self, elf):
        self.elf = elf
        self._data = {}
        self._units = None          # [Unit]
        self._ranges = None         # sorted [(start, end, unit's index)]
        self._programs = {}         # unit's index -> (file names, sequences)
        self._files = None          # base name -> {unit's index}
        self._room = None           # how many bytes may still be read, see _spend()

    def _section(self, name):
        if name not in self._data:
            self._data[name] = self.elf.section(name)
        return self._data[name]

    def _spend(self, n):
        '''Each unit has data of its own. Where many lead to the same, reading it for each has no end.'''
        if self._room is None:
            self._room = (1 << 20) + 4 * sum(len(self._section(".debug_" + name)) for name in
                                             ("info", "abbrev", "line", "ranges", "rnglists"))
        self._room -= n
        if self._room < 0:
            raise Bad("line information that overlaps")

    @_guarded
    def at(self, addr):
        '''(file, line) of the instruction at an address, or None.'''
        self._load()
        i = bisect.bisect_right(self._ranges, (addr, 1 << 64, 0)) - 1
        for k in range(i, max(-1, i - 9), -1):
            start, end, unit = self._ranges[k]
            if start <= addr < end:
                names, sequences = self._program(unit)
                for low, high, addrs, rows in sequences:
                    if low <= addr < high:
                        _, file, line, _ = rows[bisect.bisect_right(addrs, addr) - 1]
                        return (names.get(file, "?"), line) if line else None
        return None

    @_guarded
    def addresses(self, file, line):
        '''
        The addresses where code for a line of a source file starts: (line, [addresses]). The file is a
        path or the end of one. A line without code gives the next one that has some, as gdb does.
        '''
        self._load()
        if self._files is None:
            self._files = {}
            for i, u in enumerate(self._units):
                try:
                    r, names, *_ = self._header(u)
                except Bad:
                    continue
                for n in names.values():
                    self._files.setdefault(os.path.basename(n), set()).add(i)
        want = os.path.normpath(file)
        best, found, inlined = None, [], []
        for i in sorted(self._files.get(os.path.basename(want), ())):
            names, sequences = self._program(i)
            mine = {k for k, n in names.items()
                    if n == want or n.endswith("/" + want.lstrip("/")) and not want.startswith("/")}
            for low, high, addrs, rows in sequences:
                before = None
                for k, (a, f, at, stmt) in enumerate(rows):
                    if f in mine and stmt and at >= line and (best is None or at <= best) and \
                            before != (f, at):
                        if at != best:
                            best, found, inlined = at, [], []
                        # no instruction here is the line's alone: inlined, or optimized
                        empty = k + 1 < len(rows) and addrs[k + 1] == a
                        (inlined if empty else found).append(a)
                    before = f, at
        return best, sorted(set(found or inlined))

    def _load(self):
        if self._units is not None:
            return
        units, ranges = [], []
        self._units, self._ranges = units, []       # none, if this raises: it would each time
        info = self._section(".debug_info")
        at = 0
        while at + 11 <= len(info):
            self._spend(0)
            r = Reader(info, at, self.elf.order, self.elf.word)
            size, offset = r.length()
            end = r.at + size
            try:
                root = self._root(r, offset, at)
            except _DAMAGE:                     # this unit's lines are missing, not the others'
                root = None
            if root is not None:
                unit, covers = root
                ranges += [(lo, hi, len(units)) for lo, hi in covers if lo < hi and lo]
                units.append(unit)
            at = end
        self._ranges = sorted(ranges)
        self._units = units

    def _root(self, r, offset, start):
        '''(Unit, its address ranges) of the unit's first entry.'''
        version = r.u(2)
        if version >= 5:
            kind = r.u(1)
            word, abbrevs = r.u(1), r.u(offset)
            if kind in (4, 5):                  # DW_UT_skeleton, DW_UT_split_compile
                r.take(8)
            elif kind != 1:                     # not DW_UT_compile
                return None
        elif version >= 2:
            abbrevs, word = r.u(offset), r.u(1)
        else:
            return None
        code = r.uleb()
        a = Reader(self._section(".debug_abbrev"), abbrevs)
        while (n := a.uleb()) != code:          # the root's is the first, in practice
            if n == 0:
                return None
            a.uleb(), a.u(1)
            while True:
                self._spend(2)
                name, form = a.uleb(), a.uleb()
                if form == 0x21:
                    a.sleb()
                if not name and not form:
                    break
        tag, _ = a.uleb(), a.u(1)
        if tag not in (0x11, 0x4a):             # DW_TAG_compile_unit, skeleton_unit
            return None
        attrs = {}
        while True:
            name, form = a.uleb(), a.uleb()
            const = a.sleb() if form == 0x21 else None
            if not name and not form:
                break
            self._spend(2)
            attrs[name] = form, const if form == 0x21 else self._form(r, form, offset, word, version, start)
        if 0x10 not in attrs:                   # DW_AT_stmt_list
            return None
        bases = {n: attrs[k][1] for n, k in (("str", 0x72), ("addr", 0x73), ("rng", 0x74)) if k in attrs}

        def text(k):
            form, v = attrs.get(k, (None, ""))
            if isinstance(v, str):
                return v
            if form in _STRX and v is not None:
                at = bases.get("str", 8 if offset == 4 else 16) + v * offset
                raw = self._section(".debug_str_offsets")[at:at + offset]
                return self._text(".debug_str", self._int(raw))
            return ""

        def address(k):
            form, v = attrs[k]
            if form in _ADDRX:
                at = bases.get("addr", 8 if offset == 4 else 16) + v * word
                return self._int(self._section(".debug_addr")[at:at + word])
            return v
        low = address(0x11) if 0x11 in attrs else 0
        covers = []
        if 0x55 in attrs:                       # DW_AT_ranges
            form, v = attrs[0x55]
            if version < 5:
                covers = self._old_ranges(v, low, word)
            else:
                if form == 0x23:                # DW_FORM_rnglistx
                    base = bases.get("rng", 12 if offset == 4 else 20)
                    raw = self._section(".debug_rnglists")[base + v * offset:base + (v + 1) * offset]
                    v = base + self._int(raw)
                covers = self._range_list(v, low, word, bases.get("addr", 8 if offset == 4 else 16))
        elif 0x11 in attrs and 0x12 in attrs:
            high = address(0x12)
            covers = [(low, high if attrs[0x12][0] in (0x01, *_ADDRX) else low + high)]
        return Unit(attrs[0x10][1], text(0x1b), text(0x03)), covers

    def _int(self, raw):
        return int.from_bytes(raw, "little" if self.elf.order == "<" else "big")

    def _text(self, section, at):
        text = _string(self._section(section), at)
        if len(text) > 256:
            self._spend(len(text))
        return text

    def _form(self, r, form, offset, word, version, start=0):
        '''An attribute's value: a number, a str, bytes, or None.'''
        if form in _FIXED:
            return r.u(_FIXED[form])
        if form == 0x01:
            return r.u(word)
        if form == 0x08:
            return r.string()
        if form in (0x0e, 0x1f):                # strp, line_strp
            return self._text(".debug_str" if form == 0x0e else ".debug_line_str", r.u(offset))
        if form == 0x17:                        # sec_offset
            return r.u(offset)
        if form in (0x0f, 0x15, 0x1a, 0x1b, 0x22, 0x23, 0x1f01, 0x1f02):
            return r.uleb()
        if form == 0x0d:
            return r.sleb()
        if form == 0x19:                        # flag_present
            return 1
        if form == 0x10:                        # ref_addr
            return r.u(word if version == 2 else offset)
        if form in (0x1d, 0x1f20, 0x1f21):      # strings and references in another file
            r.u(offset)
            return None
        if form in (0x09, 0x18):
            return r.take(r.uleb())
        if form in (0x03, 0x04, 0x0a):
            return r.take(r.u({0x03: 2, 0x04: 4, 0x0a: 1}[form]))
        if form == 0x1e:
            return r.take(16)
        if form in (0x25, 0x26, 0x27, 0x28):    # strx1..4
            return r.u(form - 0x24)
        if form in (0x29, 0x2a, 0x2b, 0x2c):    # addrx1..4
            return r.u(form - 0x28)
        if form == 0x16:
            return self._form(r, r.uleb(), offset, word, version, start)
        raise Bad(f"form {form:#x}")

    def _old_ranges(self, at, base, word):
        out, r = [], Reader(self._section(".debug_ranges"), at, self.elf.order, word)
        while True:
            lo, hi = r.u(word), r.u(word)
            self._spend(2 * word)
            if lo == hi == 0:
                return out
            if lo == (1 << 8 * word) - 1:
                base = hi
            else:
                out.append((base + lo, base + hi))

    def _range_list(self, at, base, word, addrs):
        out, r = [], Reader(self._section(".debug_rnglists"), at, self.elf.order, word)

        def indexed():
            i = addrs + r.uleb() * word
            return self._int(self._section(".debug_addr")[i:i + word])
        while (kind := r.u(1)) != 0:
            self._spend(2)
            if kind == 1:
                base = indexed()
            elif kind == 2:
                out.append((indexed(), indexed()))
            elif kind == 3:
                lo = indexed()
                out.append((lo, lo + r.uleb()))
            elif kind == 4:
                lo, hi = r.uleb(), r.uleb()
                out.append((base + lo, base + hi))
            elif kind == 5:
                base = r.u(word)
            elif kind == 6:
                out.append((r.u(word), r.u(word)))
            elif kind == 7:
                lo = r.u(word)
                out.append((lo, lo + r.uleb()))
            else:
                raise Bad("range list")
        return out

    # ---- a unit's program
    def _header(self, unit):
        r = Reader(self._section(".debug_line"), unit.line_offset, self.elf.order, self.elf.word)
        size, offset = r.length()
        end = r.at + size
        version = r.u(2)
        if not 2 <= version <= 5:
            raise Bad(f"line table version {version}")
        word = self.elf.word
        if version == 5:
            word, _ = r.u(1), r.u(1)
        size = r.u(offset)
        program = r.at + size
        min_insn = r.u(1)
        if version >= 4:
            r.u(1)
        stmt, line_base, line_range, opcode_base = r.u(1), r.s(1), r.u(1), r.u(1)
        lengths = [0, *r.take(opcode_base - 1)]
        root = unit.comp_dir
        if version == 5:
            dirs = [d.get(1) or "" for d in self._entries(r, offset, word)]
            files = {i: (f.get(1) or "?", f.get(2, 0)) for i, f in
                     enumerate(self._entries(r, offset, word))}
        else:
            dirs = [root]
            while (d := r.string()):
                dirs.append(d)
            files, i = {}, 1
            while (f := r.string()):
                files[i] = f, r.uleb()
                r.uleb(), r.uleb()
                i += 1
        names = {}
        for i, (f, d) in files.items():
            where = dirs[d] if d < len(dirs) else ""
            # version 5 names the compilation directory itself, which can be relative
            above = "" if version == 5 and where == dirs[0] else root
            names[i] = os.path.normpath(os.path.join(above, where, f))
            if len(names[i]) > 1024:
                self._spend(len(names[i]))
        self._spend(r.at - unit.line_offset)
        return (Reader(self._section(".debug_line"), program, self.elf.order, word), names, end,
                min_insn, stmt, line_base, line_range, lengths)

    def _entries(self, r, offset, word):
        forms = [(r.uleb(), r.uleb()) for _ in range(r.u(1))]
        out = []
        for _ in range(r.uleb()):
            at = r.at
            out.append({kind: self._form(r, form, offset, word, 5) for kind, form in forms})
            if r.at == at:
                raise Bad("file names without data")
        return out

    def _program(self, i):
        '''(file names, [(start, end, addresses, rows)]): rows are (address, file, line, is_stmt).'''
        if i in self._programs:
            return self._programs[i]
        r, names, end, min_insn, default, line_base, line_range, lengths = self._header(self._units[i])
        self._spend(end - r.at)
        sequences, rows = [], []
        addr, file, line, stmt = 0, 1, 1, default
        while r.at < end:
            op = r.u(1)
            if op >= len(lengths):
                op -= len(lengths)
                addr += op // line_range * min_insn
                line += line_base + op % line_range
                rows.append((addr, file, line, stmt))
            elif op == 0:
                size = r.uleb()
                then = r.at + size
                kind = r.u(1)
                if kind == 1:
                    if rows and rows[0][0]:             # at 0: code the linker dropped
                        rows.sort(key=lambda row: row[0])
                        sequences.append((rows[0][0], addr, [row[0] for row in rows], rows))
                    rows = []
                    addr, file, line, stmt = 0, 1, 1, default
                elif kind == 2:
                    addr = r.u(size - 1)
                r.at = then
            elif op == 1:
                rows.append((addr, file, line, stmt))
            elif op == 2:
                addr += r.uleb() * min_insn
            elif op == 3:
                line += r.sleb()
            elif op == 4:
                file = r.uleb()
            elif op == 6:
                stmt = not stmt
            elif op == 8:
                addr += (255 - len(lengths)) // line_range * min_insn
            elif op == 9:
                addr += r.u(2)
            else:                                       # 5 column, 7, 10, 11, 12 and unknown ones
                for _ in range(lengths[op]):
                    r.uleb()
        self._programs[i] = names, sequences
        return self._programs[i]


_STRX = (0x1a, 0x25, 0x26, 0x27, 0x28)
_ADDRX = (0x1b, 0x29, 0x2a, 0x2b, 0x2c)
_FIXED = {0x05: 2, 0x06: 4, 0x07: 8, 0x0b: 1, 0x0c: 1, 0x11: 1, 0x12: 2, 0x13: 4, 0x14: 8, 0x20: 8,
          0x1c: 4, 0x24: 8}
