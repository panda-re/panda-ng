'''
panda.dbg's symbols (dbg.symbols): the kernel's, and those of the program and libraries mapped in the
current process. Nothing is loaded until something is asked for, and what is loaded is kept.

- The kernel's come from its own kallsyms in guest memory, modules included. osi_isf's ISF says where
  that is, and osi_isf the KASLR slide.
- A program's come from the ELF images in the process's memory, found through osi's mappings: the
  dynamic symbols and .eh_frame are there without any file. A copy of the file on the host adds
  .symtab, and a debug file the lines: add(), sysroot and debug_dirs say where to look. A host file is
  used only when it is the one the guest has mapped: its build id, or its code, is compared.
'''
import itertools
import json
import os
import re
import struct
import threading
from collections import namedtuple

from .dbgelf import Bad, Elf, SymbolTable, note_build_id

# An address, resolved: name None where no symbol holds it; base is the address of name, or of the
# module; module the file's base name, "kernel" or a kernel module's name
Location = namedtuple("Location", "addr name base module path")
Line = namedtuple("Line", "file line")
Found = namedtuple("Found", "addr name module kernel thumb", defaults=(False,))
KERNEL = 1 << 63
_ADDRESSES = ("_stext", "_etext", "_sinittext", "_einittext", "_end", "modules", "__entry_text_start",
              "__entry_text_end", "entry_SYSCALL_64", "vectors", "__start_orc_unwind_ip",
              "__stop_orc_unwind_ip", "__start_orc_unwind", "__start_notes", "__stop_notes")
_STRUCTS = ("pt_regs", "user_pt_regs", "orc_entry", "frame_record_meta", "module", "module_memory",
            "module_layout", "mod_kallsyms", "mod_arch_specific")
_X_OK = 4                       # VM_EXEC
_MOST = 4096                    # images of a process


class NoSymbols(LookupError):
    '''A name, address or line that can't be resolved, and why.'''


class Image:
    '''A program file mapped in a process.'''

    def __init__(self, syms, path, base, maps, cpu):
        self.path, self.base, self.maps = path, base, maps
        self.name = path.rsplit("/", 1)[-1] or path
        self.syms = syms
        self.file = None            # the host's copy, an Elf
        self.debug = None           # the Elf with the line tables
        self.why = None             # why there is no more than there is
        self.memory = None
        dbg = syms._dbg

        def read(at, n):
            return dbg.read_some(at, n, syms._cpu)
        self._read = read
        self.head = read(base, 4096)        # see changed()
        try:
            self.memory = Elf.image(read, base)
        except Bad:
            pass                    # e.g. its first page is not in memory now
        self.build_id = self.memory.build_id if self.memory else None
        self._find_file(cpu)
        if self.memory:
            self.bias = self.memory.bias
        elif self.file:
            self.bias = self._bias_of(self.file)
        else:
            self.bias = None
            self.why = "its headers are not in guest memory, and there is no copy on the host"
        self.elfs = [e for e in (self.debug, self.file, self.memory) if e is not None]

    def changed(self):
        '''Whether another file is here now, at the same path and addresses (dlclose and dlopen, exec),
        or its headers, with the build id, have come into memory.'''
        head = self._read(self.base, 4096)
        return bool(head) and head != self.head

    def _bias_of(self, elf):
        for start, end, offset, flags in self.maps:
            for s in elf.loads:
                if s.offset & ~4095 == offset:
                    return start - (s.vaddr & ~4095)
        raise Bad("its mappings are not the file's segments")

    def _find_file(self, cpu):
        refused = []
        for path in self.syms._candidates(self):
            try:
                elf = self.syms._open(path)
                why = self._differs(elf)
            except (OSError, Bad) as e:
                why = str(e)
            if why is None:
                self.file = elf
                break
            # of add()'s files, those with another name are only tried
            if os.path.basename(path) == self.name:
                refused.append(f"{path}: {why}")
        for path in self.syms._debug_candidates(self):
            mine = self.build_id or self.file and self.file.build_id
            try:
                elf = self.syms._open(path)
                if mine and elf.build_id == mine:
                    self.debug = elf
                    break
            except (OSError, Bad):
                continue
        if self.debug is None and self.file is not None and self.file.has_debug_info:
            self.debug = self.file
        if refused and not self.file:
            self.why = "; ".join(refused)

    def _differs(self, elf):
        '''Why a host file is not the one mapped, or None.'''
        if self.build_id and elf.build_id:
            return None if self.build_id == elf.build_id else "another build (its build id differs)"
        bias, same = self.memory.bias if self.memory else self._bias_of(elf), 0
        # all of it: another build can be the same up to what was changed. A mapping can be
        # longer than any file, which costs nothing to a guest
        top = bias + max((s.vaddr + s.filesz for s in elf.loads), default=0)
        pages = (at for start, end, _, flags in self.maps if flags & _X_OK and not flags & 2
                 for at in range(start, min(end, top), 4096))
        for at in itertools.islice(pages, 1 << 16):
            here = elf.read(at - bias, 4096)
            there = self._read(at, 4096) if len(here) >= 64 else b""
            if len(there) == 4096:
                if there[:len(here)] != here:
                    return "another build (its code differs)"
                same += 1
        return None if same else "none of its code is in guest memory to compare"

    def symbol(self, addr):
        '''The Sym at a guest address, in guest addresses, or None.'''
        if self.bias is None:
            return None
        for elf in self.elfs:
            s = self._ask(lambda: elf.symbols.at(addr - self.bias))
            if s is not None:
                return s._replace(addr=s.addr + self.bias)
        return None

    def _ask(self, question):
        '''The answer, or None from a damaged file, which `why` tells then: the others may have it.'''
        try:
            return question()
        except Bad as e:
            self.why = str(e)
            return None

    def named(self, name):
        if self.bias is None:
            return []
        for elf in self.elfs:
            found = self._ask(lambda: elf.symbols.named(name))
            if found:
                return [s._replace(addr=s.addr + self.bias) for s in found]
        return []

    def row(self, addr):
        '''The dbgelf.Row to unwind with at a guest address, or None.'''
        if self.bias is None:
            return None
        for elf in (self.file, self.memory, self.debug):
            if elf is not None:
                try:
                    row = elf.cfi.row(addr - self.bias)
                except Bad:
                    continue
                if row is not None:
                    return row
        return None

    def line(self, addr):
        if self.debug is None:
            return None
        found = self._ask(lambda: self.debug.lines.at(addr - self.bias))
        return Line(*found) if found else None

    def lines(self, file, line):
        '''(line, [addresses]) of a source line's code, in guest addresses.'''
        at, addrs = self._ask(lambda: self.debug.lines.addresses(file, line)) or (None, [])
        return at, [a + self.bias for a in addrs]

    def executable(self, addr):
        return any(s <= addr < e and f & _X_OK for s, e, _, f in self.maps)

    def __repr__(self):
        use = [f"debug {self.debug.path}"] if self.debug else []
        use += [f"file {self.file.path}"] if self.file and self.file is not self.debug else []
        why = self.why or self.memory and self.memory.partial
        return f"Image({self.path} at {self.base:#x}: {', '.join(use) or why or 'guest memory only'})"


class Kernel:
    '''The running Linux kernel: its names from kallsyms, its structures from the ISF.'''

    def __init__(self, syms, isf, slide, cpu):
        self._syms, self.slide, self.isf = syms, slide, isf
        self._raw = _read_isf(isf)
        self._addrs, self._types = {}, {}
        self.path = "kernel"
        self.debug = None
        self.why = None
        self.modules = []           # [(name, [(start, end)], SymbolTable, orc tables)]
        self._loaded = []           # _module_list() when they were read
        self._seen = None           # the stop at which it was compared
        self.text = None
        rows = None
        try:
            rows = self._kallsyms(cpu)
        except (ValueError, struct.error, IndexError) as e:
            self.why = f"no kallsyms ({e}): names from the ISF, which has one address for each name"
        if rows is None:
            rows = self._isf_symbols()
        self.symbols = SymbolTable(rows, True)
        for name in _ADDRESSES:             # what unwinding needs, while the ISF is in memory
            self.address(name)
        for name in _STRUCTS:
            self.struct(name)
        first, last = self.address("_stext"), self.address("_end")
        self.start, self.end = first or 0, last or 0
        self.text = [(a, b) for a, b in ((self.address("_stext"), self.address("_etext")),
                                         (self.address("_sinittext"), self.address("_einittext")))
                     if a and b]
        self._modules(cpu)

    def address(self, name):
        '''A symbol's address in the running kernel, from the ISF; None when it has none.'''
        if name not in self._addrs:
            found = self._object(name, "address") if self._raw else None
            if found is None and self._raw is None and (s := self.symbols.named(name)):
                return s[0].addr
            a = found and found["address"]
            self._addrs[name] = a + self.slide & (1 << 64) - 1 if a and a >= KERNEL else a
        return self._addrs[name]

    def struct(self, name):
        '''A structure's fields in the ISF: {field: {"offset": ..., "type": ...}}, or None.'''
        if name not in self._types:
            if self._raw is None:
                self._raw = _read_isf(self.isf)
            found = self._object(name, "fields")
            self._types[name] = found and {**found["fields"], "": found.get("size")}
        return self._types[name]

    def _object(self, name, key):
        # The whole file takes seconds to parse, one entry of it nothing
        want, at = json.dumps(name).encode(), -1
        decode = json.JSONDecoder().raw_decode
        while (at := self._raw.find(want, at + 1)) >= 0:
            m = re.compile(rb"\s*:\s*(?=\{)").match(self._raw, at + len(want))
            if m:
                size = 4096
                while True:
                    try:
                        value, _ = decode(self._raw[m.end():m.end() + size].decode("utf-8", "ignore"))
                        break
                    except json.JSONDecodeError:
                        if m.end() + size > len(self._raw):
                            raise Bad("the ISF is not JSON") from None
                        size *= 8
                if key in value:
                    return value
        return None

    def _isf_symbols(self):
        symbols = max((v for v in _objects(self._raw, "symbols") if "init_task" in v), key=len, default={})
        mask = (1 << 64) - 1
        return [(s["address"] + self.slide & mask, 0, 0, n) for n, s in symbols.items()
                if s.get("address", 0) >= KERNEL and not n.startswith(("$", ".")) and n]

    def _kallsyms(self, cpu):
        dbg = self._syms._dbg
        order = "<" if dbg._panda.endianness == "little" else ">"

        def need(name):
            a = self.address("kallsyms_" + name)
            if not a:
                raise Bad(f"no kallsyms_{name}")
            return a

        def read(at, n):
            data = dbg.read_some(at, n, cpu)
            if len(data) < n:
                raise Bad("unreadable")
            return data
        count = struct.unpack(order + "I", read(need("num_syms"), 4))[0]
        if not 0 < count < 1 << 22:
            raise Bad(f"{count} symbols")
        index = struct.unpack(order + "256H", read(need("token_index"), 512))
        tokens = read(need("token_table"), index[255] + 64)
        tokens = [tokens[i:tokens.index(b"\0", i, i + 1024)].decode("latin-1") for i in index]
        start = need("names")
        markers = self.address("kallsyms_markers") or 0
        names = dbg.read_some(start, markers - start if 0 < markers - start < 1 << 26 else count * 40, cpu)
        words, at = [], 0
        for _ in range(count):
            n = names[at]
            at += 1
            if n & 0x80:
                n = n & 0x7f | names[at] << 7
                at += 1
            if n > 1024:                        # KSYM_NAME_LEN is 512
                raise Bad("a name that is too long")
            words.append("".join([tokens[c] for c in names[at:at + n]]))
            at += n
        if self.address("kallsyms_offsets"):
            raw = struct.unpack(f"{order}{count}i", read(need("offsets"), 4 * count))
            base = struct.unpack(order + "Q", read(need("relative_base"), 8))[0]
            ways = ([base + (o & 0xffffffff) for o in raw],         # without, with per-CPU symbols
                    [o if o >= 0 else base - 1 - o for o in raw])
        else:
            ways = (struct.unpack(f"{order}{count}Q", read(need("addresses"), 8 * count)),)
        known = {n: self.address(n) for n in ("linux_banner", "init_task", "_stext", "vfs_read")}
        for addrs in ways:
            hits = {w[1:]: a for w, a in zip(words, addrs) if w[1:] in known}
            if hits and all(known[n] in (None, a) for n, a in hits.items()):
                return [(a, (w[0] in "tTwW") * 4 + (w[0] in "TW"), 0, w[1:])
                        for w, a in zip(words, addrs) if a >= KERNEL and w[1:2] not in ("$", ".")]
        raise Bad("its addresses are not the ISF's")

    def _modules(self, cpu):
        '''The loaded modules: struct module's list, their memory and their own symbol tables.'''
        mod = self.struct("module")
        self._raw = None
        dbg = self._syms._dbg

        def u(at, n=8):
            data = dbg.read_some(at, n, cpu)
            return int.from_bytes(data, dbg._panda.endianness) if len(data) == n else 0
        self.modules, self._loaded = [], self._module_list(cpu) or []
        for m, name, spans in self._loaded:
            rows = []
            tab = self.struct("mod_kallsyms")
            if tab and "kallsyms" in mod and (k := u(m + mod["kallsyms"]["offset"])):
                n = min(u(k + tab["num_symtab"]["offset"], 4), 1 << 18)
                data = dbg.read_some(u(k + tab["symtab"]["offset"]), 24 * n, cpu)
                strings = dbg.read_some(u(k + tab["strtab"]["offset"]), 64 * n, cpu)
                order = "<" if dbg._panda.endianness == "little" else ">"
                for s, _, _, shndx, value, size in struct.iter_unpack(order + "IBBHQQ",
                                                                      data[:len(data) // 24 * 24]):
                    text = strings[s:max(s, strings.find(b"\0", s, s + 1024))].decode("latin-1")
                    if text and text[0] not in "$." and any(a <= value < b for a, b in spans):
                        rows.append((value, (size > 0) * 2, size, text))
            orc, arch = None, self.struct("mod_arch_specific")
            if arch and "orc_unwind_ip" in arch and "arch" in mod:
                a = m + mod["arch"]["offset"]
                orc = tuple(u(a + arch[f]["offset"], s) for f, s in
                            (("orc_unwind_ip", 8), ("orc_unwind", 8), ("num_orcs", 4)))
            self.modules.append((name, spans, SymbolTable(rows, True), orc))

    def _module_list(self, cpu):
        '''[(struct module's address, name, [(start, end)])] of the loaded modules, or None: unreadable.'''
        head, mod, dbg = self.address("modules"), self.struct("module"), self._syms._dbg
        if not head or not mod or "list" not in mod or "name" not in mod:
            return None

        def u(at, n=8):
            data = dbg.read_some(at, n, cpu)
            return int.from_bytes(data, dbg._panda.endianness) if len(data) == n else 0
        out, at = [], u(head)
        if not at:
            return None
        while at and at != head and len(out) < 1000:
            m = at - mod["list"]["offset"]
            at = u(at)
            name = dbg.read_some(m + mod["name"]["offset"], 56, cpu).split(b"\0")[0].decode("latin-1")
            spans = []
            if "mem" in mod:                                    # 6.4+
                mem = self.struct("module_memory")
                for i in range(mod["mem"]["type"]["count"]):
                    a = m + mod["mem"]["offset"] + i * mem[""]
                    spans.append((u(a + mem["base"]["offset"]), u(a + mem["size"]["offset"], 4)))
            else:
                for field in ("core_layout", "init_layout"):
                    lay = self.struct("module_layout") if field in mod else None
                    if lay:
                        a = m + mod[field]["offset"]
                        spans.append((u(a + lay["base"]["offset"]), u(a + lay["size"]["offset"], 4)))
            out.append((m, name, [(a, a + n) for a, n in spans if a and n]))
        return out

    def refresh(self, cpu):
        '''Read the modules again when others are loaded: compared once at each stop. Any part of the list
        can have changed, and a new module can be where an old one was.'''
        stop = self._syms._dbg.stop_info
        if stop is not None and stop is self._seen:
            return
        self._seen = stop
        if self._module_list(cpu) not in (None, self._loaded):
            self._modules(cpu)

    def module(self, addr):
        return next((m for m in self.modules if any(a <= addr < b for a, b in m[1])), None)

    def symbol(self, addr):
        '''(Sym or None, module's name), or None where there is no kernel image.'''
        if self.start <= addr < self.end:
            return self.symbols.at(addr), "kernel"
        m = self.module(addr)
        return (m[2].at(addr), m[0]) if m else None

    def named(self, name):
        found = [(s, "kernel") for s in self.symbols.named(name) if self.start <= s.addr <= self.end]
        for m in self.modules:
            found += [(s, m[0]) for s in m[2].named(name)]
        return found

    def executable(self, addr):
        '''Whether an address is in the kernel's code, or a module's.'''
        return any(a <= addr < b for a, b in self.text) or self.module(addr) is not None

    def line(self, addr):
        if self.debug is None or not self.start <= addr < self.end:
            return None
        try:
            found = self.debug.lines.at(addr - self.slide & (1 << 64) - 1)
        except Bad as e:
            self.why, found = str(e), None
        return Line(*found) if found else None


class Symbols:
    '''dbg.symbols. Paths can be set at any time; forget() makes what is loaded be looked up again.'''

    def __init__(self, dbg):
        self._dbg = dbg
        self.isf = None                 # the kernel's ISF; default the image's, or osi_isf's argument
        self.sysroot = []               # host directories that hold the guest's files, by their paths
        self.debug_dirs = ["/usr/lib/debug"]        # searched by build id
        self.sources = []               # (prefix, replacement) for source files; see source()
        self._files = []                # add()'s
        self._elfs = {}
        self._lock = threading.RLock()
        self._cpu = None
        self.forget()

    def forget(self):
        '''Drop what was found, for files that have changed or were added since.'''
        self._images, self._maps = {}, None
        self._kernel = None             # a Kernel, or why there is none
        self._matched = False           # the files of add() were compared with it

    # ---- what to use
    def add(self, path):
        '''Use this ELF file (with symbols, or a debug file) for the program, library or kernel (a vmlinux)
        that is the same build.'''
        self._open(os.fspath(path))
        self._files.append(os.fspath(path))
        self._images, self._maps, self._matched = {}, None, False

    def map_source(self, prefix, to):
        '''Source files whose recorded path begins with prefix are in the host's directory `to`.'''
        self.sources.append((os.path.normpath(prefix), os.fspath(to)))

    def source(self, file):
        '''Where a source file is on the host: map_source()'s, else its recorded path.'''
        for prefix, to in reversed(self.sources):
            if file == prefix or file.startswith(prefix.rstrip("/") + "/"):
                return os.path.join(to, file[len(prefix.rstrip("/")) + 1:]) if file != prefix else to
        return file

    # ---- questions
    def at(self, addr, cpu=None):
        '''The Location of an address in the current process or the kernel, or None.'''
        with self._lock, self._on(cpu) as cpu:
            if addr >= KERNEL:
                k = self.kernel(cpu)
                if not isinstance(k, Kernel):
                    return None
                if not k.start <= addr < k.end:
                    k.refresh(cpu)
                found = k.symbol(addr)
                if found is None:
                    return None
                s, module = found
                m = k.module(addr) if s is None else None
                base = s.addr if s else m[1][0][0] if m else k.start
                return Location(addr, s and s.name, base, module, module)
            image = self.image(addr, cpu)
            if image is None:
                return None
            s = image.symbol(addr)
            return Location(addr, s and s.name, s.addr if s else image.base, image.name, image.path)

    def name(self, addr, cpu=None):
        '''"name+0x12", or "module+0x1234" where no symbol holds the address, or None.'''
        at = self.at(addr, cpu)
        if at is None:
            return None
        off = addr - at.base
        return (at.name or at.module) + (f"+{off:#x}" if off or not at.name else "")

    def line(self, addr, cpu=None):
        '''The Line(file, line) of an address, as recorded in the debug information, or None.'''
        with self._lock, self._on(cpu) as cpu:
            if addr >= KERNEL:
                k = self.kernel(cpu)
                return k.line(addr) if isinstance(k, Kernel) else None
            image = self.image(addr, cpu)
            return image.line(addr) if image and image.bias is not None else None

    def find(self, name, cpu=None):
        '''
        What a name stands for: [Found(addr, name, module, kernel, thumb)], best first. The current
        program's come before the kernel's in user mode, after them in kernel mode.

        name can be "read", "libc.so.6!read" or "kernel!read" (one module only), "read+0x10", or
        "file.c:12", the line's code in the current program or the kernel.

        Raises:
            NoSymbols: when there is none, with where it looked
        '''
        with self._lock, self._on(cpu) as cpu:
            m = re.fullmatch(r"(?:([^!]+)!)?([^!+]+?)(?:\+(0[xX][0-9a-fA-F]+|\d+))?", name.strip())
            if m is None:
                raise NoSymbols(f"not a name: {name!r}")
            module, word, off = m[1], m[2], int(m[3] or "0", 0)
            line = re.fullmatch(r"(.+):(\d+)", word)
            found, looked = [], []
            k = self.kernel(cpu) if module in (None, "kernel") or self._is_module(module, cpu) else None
            if isinstance(k, Kernel):
                looked.append("kernel" if module in (None, "kernel") else module)
                k.refresh(cpu)
                if not line:
                    found = [Found(s.addr + off, s.name, mod, True) for s, mod in k.named(word)
                             if module in (None, mod)]
                elif k.debug:
                    at, addrs = k.debug.lines.addresses(line[1], int(line[2]))
                    found = [Found(a + k.slide & (1 << 64) - 1, f"{line[1]}:{at}", "kernel", True)
                             for a in self._firsts(k.debug.symbols.at, addrs)]
            elif k is not None:
                looked.append(k)
            mine = []
            for image in self.images(cpu) if module != "kernel" else []:
                if module not in (None, image.name, image.path):
                    continue
                looked.append(repr(image) if image.why or line and not image.debug else image.name)
                if not line:
                    mine += [Found(s.addr + off, s.name, image.name, False, s.thumb)
                             for s in image.named(word)]
                elif image.debug and image.bias is not None:
                    at, addrs = image.lines(line[1], int(line[2]))
                    mine += [Found(a, f"{line[1]}:{at}", image.name, False)
                             for a in self._firsts(image.symbol, addrs)]
            found = found + mine if self._dbg._panda.in_kernel(cpu) else mine + found
            if not found:
                raise NoSymbols(f"no {'line' if line else 'symbol'} {word!r} in " +
                                (", ".join(looked) or f"{module or 'the current process'}: not mapped here"))
            return found

    def address(self, name, cpu=None):
        '''The address of find()'s first.'''
        return self.find(name, cpu)[0].addr

    @staticmethod
    def _firsts(symbol, addrs):
        '''Of a line's addresses the first in each function: a loop comes back to its line.'''
        out = {}
        for a in addrs:
            s = symbol(a)
            out.setdefault(s.addr if s else a, a)
        return sorted(out.values())

    # ---- the kernel
    def kernel(self, cpu=None):
        '''The Kernel, or a str: why there is none.'''
        with self._lock, self._on(cpu) as cpu:
            if not isinstance(self._kernel, Kernel):
                self._kernel = self._load_kernel(cpu)
            if not self._matched and isinstance(self._kernel, Kernel):
                self._matched = True
                self._find_vmlinux(self._kernel, cpu)
            return self._kernel

    def _is_module(self, name, cpu):
        k = self.kernel(cpu)
        return isinstance(k, Kernel) and any(m[0] == name for m in k.modules)

    def _load_kernel(self, cpu):
        isf = self.isf or self._dbg._panda.isf
        why = self._osi()
        if why:
            return why
        if not isf:
            return "kernel: osi_isf was loaded elsewhere: give its ISF as dbg.symbols.isf"
        panda = self._dbg._panda
        panda.plugins["osi"].get_current_process(cpu)           # pairs the ISF with the kernel
        report = json.loads(panda.ffi.string(panda.plugins["osi_isf"].osi_isf_report()))["pairing"]
        if report["state"] != "paired":
            return f"kernel: osi_isf is not paired with it ({report.get('detail') or report['state']})"
        if panda.bits != 64:
            return f"kernel: no symbols for a {panda.bits}-bit one yet"
        return Kernel(self, isf, report["slide"], cpu)

    def _find_vmlinux(self, k, cpu):
        mine = None
        for path in self._files:
            try:
                elf = self._open(path)
                if elf.symbols.named("init_task"):
                    mine = mine or self._kernel_build_id(k, cpu)
                    if mine and elf.build_id == mine:
                        k.debug = elf
                    else:
                        k.why = f"{path}: another build than the running kernel"
            except (OSError, Bad):              # it may be a program's; Image says why then
                continue

    def _kernel_build_id(self, k, cpu):
        start, stop = k.address("__start_notes"), k.address("__stop_notes")
        return note_build_id(self._dbg.read_some(start, stop - start, cpu)) if start and stop else None

    def _osi(self):
        '''Load osi_isf if it isn't. None, or why it can't be.'''
        panda = self._dbg._panda
        if "osi_isf" in panda.plugins:
            return None
        if "osi" in panda.plugins and "osi_linux" in panda.plugins:
            return "kernel: osi_linux is loaded, and symbols need osi_isf"
        isf = self.isf or panda.isf
        if not isf or not os.path.isfile(isf):
            return "no ISF: set dbg.symbols.isf, or load osi_isf with isf="
        if "osi" not in panda.plugins:
            panda.load_plugin("osi", {"disable-autoload": "true"})
        panda.load_plugin("osi_isf", {"isf": isf})
        return None

    # ---- the process
    def images(self, cpu=None):
        '''The Images of the current process: the program, its libraries, the vdso.'''
        with self._lock, self._on(cpu) as cpu:
            stop = self._dbg.stop_info
            # a snapshot can be loaded during a stop, which leaves stop_info: the registers tell
            key = stop, cpu.cpu_index, self._dbg._panda.current_asid(cpu), self._dbg.pc(cpu), self._dbg.sp(cpu)
            if stop is not None and self._maps and self._maps[0][0] is stop and self._maps[0] == key:
                return self._maps[1]
            out = []
            if self._osi() is None:
                out = self._find_images(cpu)
            self._maps = (key, out) if stop is not None else None
            return out

    def _find_images(self, cpu):
        panda = self._dbg._panda
        proc = panda.get_current_process(cpu)
        if not proc:
            return []
        key = proc.pid, proc.create_time, panda.current_asid(cpu)
        files, out = {}, []
        for m in panda.get_mappings(cpu):
            name = panda.ffi.string(m.file).decode("utf-8", "replace") if m.file else None
            span = m.base, m.base + m.size, m.offset, m.flags
            if name:
                files.setdefault(name, []).append(span)
            elif m.flags & _X_OK and self._dbg.read_some(m.base, 4, cpu) == b"\x7fELF":
                files["[vdso]"] = [span]
        for path, maps in files.items():
            if not any(f & _X_OK for *_, f in maps):
                continue
            maps.sort()
            # one library mapped twice is two images
            starts = [i for i, m in enumerate(maps) if m[2] == 0 and not m[3] & 2] or [0]
            # (a program can map one thousands of times)
            for i, end in itertools.islice(zip(starts, [*starts[1:], len(maps)]), _MOST):
                first, mine = maps[i], maps[i:end]
                if len(out) >= _MOST or not any(f & _X_OK for *_, f in mine):
                    continue
                k = key, path, first[0]
                if k not in self._images or self._images[k].maps != mine or self._images[k].changed():
                    try:
                        self._images[k] = Image(self, path, first[0], mine, cpu)
                    except Bad:
                        continue
                out.append(self._images[k])
        if len(self._images) > 512:             # those of processes that are gone
            now = {id(i) for i in out}
            self._images = {k: v for k, v in self._images.items() if id(v) in now}
        return sorted(out, key=lambda i: i.base)

    def image(self, addr, cpu=None):
        '''The Image that holds an address of the current process, or None.'''
        return next((i for i in self.images(cpu)
                     if any(s <= addr < e for s, e, _, _ in i.maps)), None)

    # ---- host files
    def _candidates(self, image):
        # a copy can have any name: the comparison decides
        yield from sorted(self._files, key=lambda f: os.path.basename(f) != image.name)
        for root in self._roots():
            path = os.path.join(root, image.path.lstrip("/"))
            if _inside(root, path):
                yield path

    def _roots(self):
        return [self.sysroot] if isinstance(self.sysroot, (str, os.PathLike)) else self.sysroot

    def _debug_candidates(self, image):
        build_id = image.build_id or image.file and image.file.build_id
        for f in self._files:
            try:
                elf = self._open(f)
                if elf.has_debug_info and build_id and elf.build_id == build_id:
                    yield f
            except (OSError, Bad):              # removed or damaged since add()
                continue
        if build_id:
            path = os.path.join(".build-id", build_id[:2], build_id[2:] + ".debug")
            yield from (os.path.join(d, path) for d in self.debug_dirs)
            yield from (p for r in self._roots() if _inside(r, p := os.path.join(r, "usr/lib/debug", path)))
        try:
            link = image.file and image.file.debug_link
        except Bad:
            link = None
        if link and os.path.basename(link[0]) == link[0]:       # the file's to choose, so a name only
            here = os.path.dirname(image.file.path)
            yield from (p for p in (os.path.join(here, link[0]), os.path.join(here, ".debug", link[0]))
                        if _inside(here, p))

    def _open(self, path):
        stat = os.stat(path)
        key = path, stat.st_mtime_ns, stat.st_size
        if key not in self._elfs:
            self._elfs[key] = Elf.open(path)
        return self._elfs[key]

    def _on(self, cpu):
        return _On(self, cpu)


class _On:
    '''The vCPU whose memory the images read, while a question is answered.'''

    def __init__(self, syms, cpu):
        self.syms, self.cpu = syms, cpu

    def __enter__(self):
        self.before = self.syms._cpu
        self.syms._cpu = self.cpu or self.before or self.syms._dbg.cpu
        return self.syms._cpu

    def __exit__(self, *exc):
        self.syms._cpu = self.before


def _inside(root, path):
    '''Whether a path, which a guest can have chosen, is a file in a directory: not through `..` or a link.'''
    path, root = os.path.realpath(path), os.path.realpath(root)
    return os.path.commonpath([root, path]) == root and os.path.isfile(path)


def _read_isf(path):
    import bz2
    import gzip
    import lzma
    opener = {".xz": lzma.open, ".gz": gzip.open, ".bz2": bz2.open}.get(os.path.splitext(path)[1], open)
    with opener(path, "rb") as f:
        return f.read()


def _objects(raw, name):
    '''Each JSON object that is the value of a key `name`.'''
    text = raw.decode("utf-8", "replace")
    for m in re.finditer(rf'"{name}"\s*:\s*(?=\{{)', text):
        try:
            yield json.JSONDecoder().raw_decode(text, m.end())[0]
        except json.JSONDecodeError:
            pass
