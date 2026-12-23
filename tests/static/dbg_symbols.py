"""pandare2's ELF, unwind and line table readers (dbgelf, dbgstack) without an engine or a guest.

Run: python3 tests/static/dbg_symbols.py
On tests/programs/frames.c's files: symbols, build ids and lines are those of the source; an image
in memory (no sections) unwinds as the file does; on AArch64 the code of each function says the same about
its return address as its CFI, at every instruction. Then x86 call instructions, DWARF expressions, and
damaged files, which raise dbgelf.Bad and nothing else, and end. Last dbg.symbols and backtraces on a
stand-in for the debugger and its guest's memory.
"""
import base64
import importlib.util
import os
from pathlib import Path
import random
import struct
import sys
import tempfile
import time
import types
import unittest
import zlib

PANDA_TEST = dict(area="debugger", tier="static")

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/programs"))
from frames_programs import PROGRAMS  # noqa: E402

package = types.ModuleType("pandare2")          # not the real one, which loads the engine's bindings
package.__path__ = [str(ROOT / "python/core/pandare2")]
sys.modules["pandare2"] = package


def module(name):
    spec = importlib.util.spec_from_file_location(f"pandare2.{name}", ROOT / f"python/core/pandare2/{name}.py")
    m = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


dbgelf, dbgsyms, dbgstack = module("dbgelf"), module("dbgsyms"), module("dbgstack")
FILES = {k: base64.b64decode(v) for k, v in PROGRAMS.items()}
SOURCE = (ROOT / "tests/programs/frames.c").read_text().split("\n")


def line(mark):
    return next(i for i, s in enumerate(SOURCE, 1) if f"LINE: {mark} " in s)


def functions(elf):
    return [dbgelf.Sym(a, size, name) for a, rank, size, name in elf.symbols.rows if rank & 4 and size]


def in_memory(data, base=0x7f0000001000):
    """The Elf of an image as a guest has it: segments at base, nothing else."""
    file = dbgelf.Elf(data=data)
    memory = {}
    for s in file.loads:
        for i in range(s.filesz):
            memory[base + s.vaddr + i] = data[s.offset + i]

    def read(at, n):
        out = bytearray()
        while len(out) < n and at + len(out) in memory:
            out.append(memory[at + len(out)])
        return bytes(out)
    return dbgelf.Elf.image(read, base)


def sym(name, value, size=16):
    return struct.pack("<IBBHQQ", name, 0x12, 0, 1, value, size)


def make(sections, segments=()):
    """A small ELF64 file: sections {name: (type, bytes, link)}, segments [(type, flags, address, bytes)]."""
    out, heads, rows = bytearray(64 + 56 * len(segments)), b"", bytes(64)
    for kind, flags, addr, data in segments:
        out += bytes(-len(out) % 4096)
        heads += struct.pack("<IIQQQQQQ", kind, flags, len(out), addr, addr, len(data), len(data), 4096)
        out += data
    names = b"\0" + b"\0".join(n.encode() for n in sections) + b"\0.shstrtab\0"
    for name, (kind, data, link) in [*sections.items(), (".shstrtab", (3, names, 0))]:
        rows += struct.pack("<IIQQQQIIQQ", names.index(b"\0" + name.encode() + b"\0") + 1, kind, 0, 0, len(out),
                            len(data), link, 0, 1, 24)
        out += data
    out[:64] = b"\x7fELF\2\1\1" + bytes(9) + struct.pack(
        "<HHIQQQIHHHHHH", 3, 62, 1, 0, 64, len(out), 0, 64, 56, len(segments), 64, len(rows) // 64,
        len(rows) // 64 - 1)
    out[64:64 + len(heads)] = heads
    return bytes(out) + rows


def compressed(data, section):
    """The file with a section marked as compressed, which its contents aren't."""
    elf, out = dbgelf.Elf(data=data), bytearray(data)
    offset = elf.sections[section].offset
    i = next(i for i, r in enumerate(elf._by_index) if r[4] == offset)
    struct.pack_into("<Q", out, elf._shoff + 64 * i + 8, 0x800)
    return bytes(out)


def block(data):
    return struct.pack("<I", len(data)) + data


def with_lines(files=b"\0\0\0\0", line_range=14, info=None, abbrev=b"\1\x11\0\x10\x17\x11\1\x12\7\0\0\0", **sections):
    """A file with one unit, of version 5, for 0x1000-0x1100, and its line table."""
    head = bytes([1, 1, 1, 0xfb, line_range, 13]) + bytes(12) + files
    program = b"\0\x09\2" + struct.pack("<Q", 0x1000) + b"\x12\x20\2\x10\0\1\1"
    line = block(struct.pack("<HBBI", 5, 8, 0, len(head)) + head + program)
    if info is None:
        info = block(struct.pack("<HBBI", 5, 1, 8, 0) + b"\1" + struct.pack("<IQQ", 0, 0x1000, 0x100))
    return make({".debug_info": (1, info, 0), ".debug_abbrev": (1, abbrev, 0), ".debug_line": (1, line, 0),
                 **{f".{k}": (1, v, 0) for k, v in sections.items()}})


class Guest:
    """What Symbols and backtraces use of a Debugger: memory {address: bytes}, one process and its mappings."""

    def __init__(self, memory=None, maps=()):
        self.memory, self.maps, self.regs = memory or {}, list(maps), {}
        self.stop_info, self.cpu = object(), types.SimpleNamespace(cpu_index=0)
        proc = types.SimpleNamespace(pid=1, create_time=5, asid=0x1000)
        self._panda = types.SimpleNamespace(
            bits=64, endianness="little", arch_name="x86_64", isf=None, plugins={"osi": 1, "osi_isf": 1},
            ffi=types.SimpleNamespace(string=lambda s: s), get_current_process=lambda cpu: proc,
            current_asid=lambda cpu: 0x1000, in_kernel=lambda cpu: False, get_mappings=lambda cpu: [
                types.SimpleNamespace(base=b, size=n, offset=o, flags=f, file=p.encode())
                for b, n, o, f, p in self.maps])
        self.symbols = dbgsyms.Symbols(self)
        self.symbols.kernel = lambda cpu=None: "no kernel here"

    @classmethod
    def running(cls, data, base=0x400000, path="/bin/x"):
        """With a file mapped at base, as the kernel does it."""
        guest = cls()
        for s in dbgelf.Elf(data=data).loads:
            start, offset = base + s.vaddr & ~4095, s.offset & ~4095
            code = data[offset:s.offset + s.filesz]
            guest.memory[start] = code + bytes(-len(code) % 4096)
            guest.maps.append((start, len(guest.memory[start]), offset, 5 if s.flags & 1 else 1, path))
        return guest

    def next_stop(self):
        self.stop_info = object()

    def read_some(self, at, n, cpu=None):
        return next((d[at - a:at - a + n] for a, d in self.memory.items() if a <= at < a + len(d)), b"")

    def pc(self, cpu=None):
        return self.regs.get("pc", 0)

    def sp(self, cpu=None):
        return self.regs.get("RSP", 0)

    def word(self, cpu=None):
        return 8

    def reg(self, name, cpu=None):
        return self.regs.get(name, 0)

    def eval(self, text, scope=None):
        return eval(text, dict(scope or {}))


class OnGuest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def file(self, data, name="x"):
        path = os.path.join(self.dir.name, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def test_damaged_host_files(self):
        data = FILES["x86_64"]
        where = 0x400000 + dbgelf.Elf(data=data).symbols.named("deepest")[0].addr
        # its symbols, its lines: the name comes from elsewhere or is missing, and `why` says it
        guest = Guest.running(data)
        guest.symbols.add(self.file(compressed(data, ".symtab")))
        self.assertTrue(guest.symbols.name(where).startswith("x+0x"))
        self.assertIn(".symtab", repr(guest.symbols.images()) + str(guest.symbols.images()[0].why))
        guest = Guest.running(data)
        guest.symbols.add(self.file(compressed(data, ".debug_line")))
        self.assertEqual(guest.symbols.name(where), "deepest")
        self.assertIsNone(guest.symbols.line(where))
        # removed since add()
        guest = Guest.running(data)
        guest.symbols.add(self.file(data))
        os.remove(self.file(data))
        self.assertTrue(guest.symbols.name(where).startswith("x+0x"))

    def test_sysroot_only(self):
        """A path that the guest chose leads to no file outside of the sysroot."""
        data = FILES["x86_64"]
        secret, root = self.file(data, "secret"), os.path.join(self.dir.name, "root")
        self.file(data, "root/bin/x")
        os.symlink(secret, os.path.join(root, "link"))
        os.symlink("bin/x", os.path.join(root, "good"))
        for path, found in (("/bin/x", True), ("/good", True), ("/../secret", False), ("/link", False)):
            guest = Guest.running(data, path=path)
            guest.symbols.sysroot = root
            self.assertEqual(guest.symbols.images()[0].file is not None, found, path)
        # .gnu_debuglink: a name beside the file, and a file: opening a FIFO would wait for ever
        os.mkfifo(os.path.join(root, "bin/fifo"))
        opened, real = [], guest.symbols._open
        guest.symbols._open = lambda path: opened.append(path) or real(path)
        for name, there in (("../../secret", False), (secret, False), ("fifo", False), ("x", True)):
            image = types.SimpleNamespace(build_id=None, file=types.SimpleNamespace(
                build_id=None, path=os.path.join(root, "bin/x"), debug_link=(name, 0)))
            self.assertEqual(bool(list(guest.symbols._debug_candidates(image))), there, name)
        self.assertIn("not a file", dbgstack.source_text(guest, "/dev/zero", 1))

    def test_other_build(self):
        """Without build ids, code that is the same for 24 KiB and differs after that is another build."""
        def build(shift):
            code = b"\x90" * 0x6000 + b"\xcc" * shift + b"\xc3" * (4096 - shift)
            data = make({".symtab": (2, bytes(24) + sym(1, 0x7000 + shift), 2), ".strtab": (3, b"\0g\0", 0)},
                        [(1, 4, 0, b""), (1, 5, 0x1000, code)])
            return data[:64 + 8] + struct.pack("<QQQQQ", 0, 0, 0, 4096, 4096) + data[64 + 48:]
        guest = Guest.running(build(0))
        guest.symbols.add(self.file(build(64), "other/x"))
        self.assertIsNone(guest.symbols.images()[0].file)
        self.assertIn("another build", guest.symbols.images()[0].why)
        guest.symbols.add(self.file(build(0)))
        self.assertEqual(guest.symbols.name(0x407000), "g")
        # a mapping of 1 TB of it is not compared to its end
        guest.symbols.forget()
        guest.maps = [(b, 1 << 40 if f & 4 else n, o, f, p) for b, n, o, f, p in guest.maps]
        start = time.monotonic()
        self.assertEqual(guest.symbols.name(0x407000), "g")
        self.assertLess(time.monotonic() - start, 5)

    def test_file_replaced(self):
        """Another build at the same path and addresses (dlclose, dlopen); headers that were not in memory."""
        old = FILES["x86_64-lib"]
        elf, new = dbgelf.Elf(data=old), bytearray(old)
        new[old.index(b"GNU\0") + 4] ^= 1
        new[old.index(b"frames_outer\0", elf.sections[".dynstr"].offset)] = ord("F")
        where = 0x400000 + elf.symbols.named("frames_outer")[0].addr
        guest, other = Guest.running(old), Guest.running(bytes(new))
        self.assertEqual(guest.symbols.name(where), "frames_outer")
        first = guest.symbols.images()[0]
        guest.next_stop()
        self.assertIs(guest.symbols.images()[0], first)         # not read again
        guest.memory = other.memory
        guest.next_stop()
        self.assertEqual(guest.symbols.name(where), "Frames_outer")
        head = guest.memory.pop(0x400000)
        guest.symbols.forget()
        self.assertTrue(guest.symbols.name(where).startswith("x+0x"))
        guest.memory[0x400000] = head
        guest.next_stop()
        self.assertEqual(guest.symbols.name(where), "Frames_outer")

    def test_state_loaded_at_a_stop(self):
        guest = Guest.running(FILES["x86_64"])
        where = guest.maps[0][0]
        self.assertIsNotNone(guest.symbols.image(where))
        guest.maps, guest.regs["pc"] = [], 0x1234               # loadvm: the same Stop, another process
        self.assertIsNone(guest.symbols.image(where))

    def test_many_mappings(self):
        """Ends soon for a program that maps a file 60000 times."""
        guest = Guest()
        guest.maps = [(0x10000000 + 8192 * i, 4096, 0, 5, "/bin/x") for i in range(60000)]
        start = time.monotonic()
        self.assertGreater(len(guest.symbols.images()), 1000)
        self.assertLess(time.monotonic() - start, 5)

    def test_token_without_end(self):
        """kallsyms that make no sense are refused as Kernel expects it."""
        guest = Guest()
        at = {name: 1 << 63 | i << 20 for i, name in enumerate(("num_syms", "token_index", "token_table", "names"))}
        addrs = {f"kallsyms_{n}": a for n, a in at.items()}
        guest.memory = dict(zip(at.values(), (struct.pack("<I", 5), bytes(512), b"a" * 64, bytes(4096))))
        real, dbgsyms._read_isf = dbgsyms._read_isf, lambda path: b"{}"
        self.addCleanup(setattr, dbgsyms, "_read_isf", real)

        class Known(dbgsyms.Kernel):
            address = lambda self, name: addrs.get(name)
            struct = lambda self, name: None
        self.assertIn("no kallsyms", Known(guest.symbols, "isf", 0, guest.cpu).why)

    def test_module_replaced(self):
        """rmmod a, insmod b: struct module and the code are where a's were. And one from the list's middle."""
        def field(offset):
            return {"offset": offset}
        head, code = 1 << 63 | 0x1000, 1 << 63 | 0x100000
        guest = Guest()
        k = dbgsyms.Kernel.__new__(dbgsyms.Kernel)
        k.__dict__.update(
            _syms=guest.symbols, slide=0, start=0, end=0, text=[], debug=None, why=None, modules=[], _raw=b"",
            _loaded=[], _seen=None, symbols=dbgelf.SymbolTable([], True), _addrs={"modules": head},
            _types={"module": {"list": field(0), "name": field(16), "core_layout": field(96)},
                    "module_layout": {"base": field(0), "size": field(8)}, "mod_kallsyms": None,
                    "mod_arch_specific": None})
        guest.symbols.kernel = lambda cpu=None: k

        def load(*names):
            at = [1 << 63 | 0x10000 * (i + 1) for i in range(len(names))]
            ring = [head, *at, head]
            guest.memory = {head: struct.pack("<QQ", ring[1], ring[-2])}
            for i, (a, name) in enumerate(zip(at, names)):
                guest.memory[a] = struct.pack("<QQ80sQII", ring[i + 2], ring[i], name.encode(),
                                              code + 0x10000 * i, 4096, 0)
            guest.next_stop()
        load("a", "b", "c")
        k._modules(guest.cpu)
        self.assertEqual(guest.symbols.name(code + 8), "a+0x8")
        load("d", "e", "c")
        self.assertEqual(guest.symbols.name(code + 8), "d+0x8")
        self.assertEqual(guest.symbols.name(code + 0x10008), "e+0x8")
        load("d")
        self.assertIsNone(guest.symbols.name(code + 0x10008))
        guest.memory = {}                       # the kernel's memory is not mapped here
        guest.next_stop()
        self.assertEqual(guest.symbols.name(code + 8), "d+0x8")

    def test_signal_trampoline(self):
        """A handler returns to __restore_rt's first instruction: that is its frame, not what is before it."""
        guest = Guest()
        walk = dbgstack._Walk(guest, guest.cpu)
        table = dbgelf.SymbolTable([(0x1000, 6, 0x100, "before"), (0x1100, 0, 9, "__restore_rt"),
                                    (0x1200, 6, 0x100, "after")], True)
        row = dbgelf.Row(("reg", 7, 0), {}, 16, True, False, 0x10ff, 0x1109)
        guest.symbols.image = lambda addr, cpu=None: types.SimpleNamespace(
            executable=lambda a: True, symbol=table.at, row=lambda a: row._replace(signal=a >> 8 == 0x11))
        for pc, name in ((0x1100, "__restore_rt"), (0x1240, "after")):
            state, *_ = walk.returned(pc, {}, "cfi", True)
            self.assertEqual(table.at(state.at).name, name)
        self.assertFalse(walk.returned(0x1200, {}, "cfi", True)[0].exact)       # after a call that ends it

    def test_return_address_register(self):
        """AArch64: x30 without a rule has the return address at the innermost frame only."""
        guest = Guest()
        guest._panda.arch_name = "aarch64"
        walk = dbgstack._Walk(guest, guest.cpu)
        image = types.SimpleNamespace(name="x", executable=lambda a: True, symbol=lambda a: None)
        guest.symbols.image = lambda addr, cpu=None: image
        row = dbgelf.Row(("reg", 31, 0), {}, 30, False, False, 0, 100)
        regs = {31: 0x5000, 29: 0, 30: 0x1010}
        state, how, sure = walk.cfi(dbgstack._State(0x2000, regs, False, True), row, image)
        self.assertEqual((state.pc, how, sure), (0x1010, "cfi", True))
        # after a system call the pc is past the instruction too, and x30 is as it was
        self.assertEqual(walk.cfi(dbgstack._State(0x2000, regs, False, False), row, image)[0].pc, 0x1010)
        with self.assertRaises(dbgstack._End):
            walk.cfi(dbgstack._State(0x1010, regs, False, False), row, image)


class Files(unittest.TestCase):
    def test_symbols(self):
        for key, data in FILES.items():
            elf = dbgelf.Elf(data=data)
            want = ["frames_outer", "frames_inner"] if key.endswith("-lib") else ["middle", "deepest", "go"]
            for name in want:
                sym, = elf.symbols.named(name)
                self.assertEqual(elf.symbols.at(sym.addr), sym)
                self.assertEqual(elf.symbols.at(sym.addr + sym.size - 1), sym)
            self.assertEqual(len(elf.build_id), 40)

    def test_lines(self):
        for key, data in FILES.items():
            elf = dbgelf.Elf(data=data)
            for mark in ["outer"] if key.endswith("-lib") else ["middle", "deepest", "callback", "main"]:
                at, addrs = elf.lines.addresses("frames.c", line(mark))
                self.assertEqual(at, line(mark), (key, mark))
                self.assertTrue(addrs, (key, mark))
                for a in addrs if mark in ("middle", "deepest") else []:  # others share their first address
                    self.assertEqual(elf.lines.at(a), ("/src/frames/frames.c", line(mark)))
            self.assertEqual(elf.lines.addresses("other.c", 1), (None, []))
            self.assertEqual(elf.lines.addresses("frames.c", 99999), (None, []))

    def test_image(self):
        for key, data in FILES.items():
            file, image = dbgelf.Elf(data=data), in_memory(data)
            self.assertEqual(image.build_id, file.build_id)
            self.assertFalse(image.symbols.complete)
            if key.endswith("-lib"):
                self.assertEqual(image.symbols.named("frames_outer"), file.symbols.named("frames_outer"))
            for f in functions(file):
                for a in range(f.addr, f.addr + f.size):
                    self.assertEqual(image.cfi.row(a), file.cfi.row(a), (key, f, hex(a)))

    def test_incomplete_table(self):
        table = dbgelf.SymbolTable([(0x100, 6, 0x10, "a"), (0x200, 6, 0x10, "b"), (0x300, 0, 0, "c")], False)
        self.assertEqual(table.at(0x10f).name, "a")
        self.assertIsNone(table.at(0x110))
        self.assertIsNone(table.at(0x300))      # it has no size, and others may be missing

    def test_thumb(self):
        elf = dbgelf.Elf(data=FILES["aarch64"])
        elf.is64, elf.order, elf.machine = False, "<", 40
        row = [struct.pack("<IIIBBH", n, value, 8, 2, 0, 1) for n, value in ((1, 0x1001), (3, 0x1008))]
        rows, thumb = elf._parse_symbols(b"".join(row), b"\0t\0a\0")
        table = dbgelf.SymbolTable(rows, True, thumb)
        self.assertEqual(table.named("t"), [(0x1000, 8, "t", True)])
        self.assertEqual(table.at(0x1000).name, "t")
        self.assertEqual(table.named("a"), [(0x1008, 8, "a", False)])

    def test_arm64_code(self):
        checked = known = 0
        files = [dbgelf.Elf(data=FILES[k]) for k in ("aarch64", "aarch64-lib")]
        for elf, f in ((e, f) for e in files for f in functions(e)):
            code = elf.read(f.addr, f.size)
            for a in range(f.addr, f.addr + f.size, 4):
                row = elf.cfi.row(a)
                if row is None:
                    continue
                got, up = dbgstack._arm64_state(code, f.addr, a)
                if got in ("record", "gone"):
                    self.assertIn(30, row.rules, (f.name, hex(a)))
                if got == "record":     # [x29] is x29 and x30, side by side
                    self.assertEqual(row.rules[30][1], row.rules[29][1] + 8, (f.name, hex(a)))
                    self.assertIn(up, (None, -row.rules[29][1]), (f.name, hex(a)))
                    known += up is not None
                if 30 not in row.rules:
                    self.assertIn(got, ("lr", None, "gone"), (f.name, hex(a)))
                checked += got is not None
        self.assertGreater(checked, 40)
        self.assertGreater(known, 0)


class Pieces(unittest.TestCase):
    def test_calls(self):
        for text, is_call in (("e800000000", 1), ("ffd0", 1), ("41ffd3", 1), ("ff1500000000", 1),
                              ("ff5008", 1), ("ff542408", 1), ("ff9000010000", 1), ("ff14c500000000", 1),
                              ("ffe0", 0), ("90909090", 0), ("e900000000", 0), ("ff30", 0)):
            code = bytes.fromhex(text)
            self.assertEqual(dbgstack._after_call(bytes(7 - len(code)) + code), bool(is_call), text)

    def test_dap_lines(self):
        """A client that counts lines from 0 gets them, and gives them, so."""
        dapframes = module("dapframes")
        frame = types.SimpleNamespace(index=0, pc=0x1000, kernel=False, module="x", where="f", sure=True,
                                      file="/src/a.c", line=12)
        trace = dbgstack.Backtrace([frame])
        trace.complete = True
        asked = []
        dapframes._source_breakpoint = lambda session, path, line, *rest: asked.append(line) or \
            types.SimpleNamespace(id=1, line=line, addr=0x1000)
        for client, line in (({}, 12), ({"linesStartAt1": True}, 12), ({"linesStartAt1": False}, 11)):
            guest = Guest()
            guest.bt = lambda cpu: trace
            session = types.SimpleNamespace(dbg=guest, _client=client, _ref=lambda pc, cpu: hex(pc))
            row, = dapframes.stack_trace(session, guest.cpu, {})["stackFrames"]
            self.assertEqual(row["line"], line)
            bp, = dapframes.set_breakpoints(session, {"source": {"path": "/src/a.c"},
                                                      "breakpoints": [{"line": line}]})["breakpoints"]
            self.assertEqual((bp["line"], asked.pop()), (line, 12))

    def test_arguments(self):
        """b, x and disas: what the prompt's scope has is Python, as it was; else a name."""
        class Number:
            pc = 0x1234

            def __int__(self):
                return 0x77
        scope = dict(stop=Number(), n=Number(), i=5, main=lambda: 0, os=os)
        guest = Guest()
        for text, want in (("stop.pc", 0x1234), ("n", 0x77), ("i", 5), ("i + 1", 6), ("0x10", 16)):
            self.assertIsNone(dbgstack.named(text, scope), text)
            self.assertEqual(dbgstack.resolve(guest, text, scope), want)
        for text in ("main", "vfs_read", "read+0x10", "libc.so.6!read", "foo.isra.0", "frames.c:12"):
            self.assertEqual(dbgstack.named(text, scope), text)

    def test_arm64_code_ends(self):
        # sub sp, sp, #1 in a loop: the stack's depth is another each time round
        code = struct.pack("<8002I", 0xd10007ff, *[0xd503201f] * 8000, 0x17ffffff - 8000)
        start = time.monotonic()
        self.assertEqual(dbgstack._arm64_state(code, 0, 0x100), (None, None))
        self.assertLess(time.monotonic() - start, 5)

    def test_expression(self):
        # the PLT's: rsp + 8 + (((rip & 15) >= 11) << 3)
        expr = bytes.fromhex("77088000 3f1a3b2a3324 22".replace(" ", ""))
        for rip, want in ((0x1000, 0x5008), (0x100b, 0x5010)):
            self.assertEqual(dbgelf.evaluate(expr, {7: 0x5000, 16: rip}, None), want)
        for bad in (b"", b"\x22", b"\x2f\xfd\xff", b"\xff"):
            with self.assertRaises(dbgelf.Bad):
                dbgelf.evaluate(bad, {}, None)

    def test_damaged(self):
        rng = random.Random(1)
        for turn in range(400):
            data = bytearray(rng.choice(list(FILES.values())))
            for _ in range(rng.choice((1, 4, 40))):
                data[rng.randrange(len(data))] = rng.randrange(256)
            if turn % 4 == 0:
                data = data[:rng.randrange(len(data))]
            try:
                elf = dbgelf.Elf(data=bytes(data))
            except dbgelf.Bad:
                continue
            for ask in (lambda: elf.build_id, lambda: elf.symbols.at(0x380), lambda: elf.debug_link,
                        lambda: elf.cfi.row(0x380), lambda: elf.cfi.row(0x3a0),
                        lambda: elf.lines.at(0x380), lambda: elf.lines.addresses("frames.c", 40)):
                try:
                    ask()
                except dbgelf.Bad:
                    pass

    def test_damaged_lines(self):
        nest = block(struct.pack("<HBBI", 5, 1, 8, 0) + b"\1" + b"\x16" * 5000)
        text = block(struct.pack("<HBBI", 5, 1, 8, 0) + b"\1a\0" + struct.pack("<QQ", 0x1000, 0x100))
        elf = dbgelf.Elf(data=with_lines())
        self.assertEqual(elf.lines.at(0x1000), ("?", 1))
        self.assertIsNone(elf.lines.at(0x2000))
        for data in (with_lines(line_range=0), with_lines(info=nest, abbrev=b"\1\x11\0\x10\x16\0\0\0"),
                     with_lines(info=text, abbrev=b"\1\x11\0\x10\x08\x11\1\x12\7\0\0\0")):
            try:
                self.assertIsNone(dbgelf.Elf(data=data).lines.at(0x1000))
            except dbgelf.Bad:
                pass

    def test_ends(self):
        """What a guest can write to keep a reader busy: each ends soon, whatever it answers."""
        def ask(question):
            start = time.monotonic()
            try:
                question()
            except dbgelf.Bad:
                pass
            self.assertLess(time.monotonic() - start, 5)
        u64s = lambda *v: struct.pack(f"<{len(v)}Q", *v)       # noqa: E731
        # a GNU hash chain through 256 MB of zeros
        dynamic = u64s(5, 0x5000, 6, 0x4000, 10, 100, 0x6ffffef5, 0x3000, 0, 0)
        data = make({}, [(1, 4, 0, bytes(4096)), (2, 4, 0x2000, dynamic)])
        pages = {0: data[:4096], 0x2000: dynamic, 0x3000: struct.pack("<5I", 1, 1, 0, 0, 1)}
        ask(lambda: dbgelf.Elf.image(lambda at, n: pages[at][:n] if at in pages else
                                     bytes(n) if at + n <= 256 << 20 else b"", 0).symbols)
        # 60000 note segments that lead to the same notes
        notes = {0: make({}, [(1, 4, 0, b"")] + [(4, 4, 1 << 20, b"")] * 2000)[:64 + 56 * 2001]}
        head = bytearray(notes[0])
        for i in range(1, 2001):
            struct.pack_into("<QQ", head, 64 + 56 * i + 32, 65536, 65536)
        ask(lambda: dbgelf.Elf.image(lambda at, n: bytes(head[at:at + n]) if at < 1 << 20 else bytes(n), 0).build_id)
        # names: all the same, and each the rest of a long string
        ask(lambda: dbgelf.SymbolTable([(16 * i, 6, 16, "a") for i in range(200000)], False).named("a"))
        rows = b"".join(sym(1 + i, 0x1000 + i) for i in range(50000))
        for text in (b"a" * 60000, b"a" * (1 << 20)):
            ask(lambda: dbgelf.Elf(data=make({".symtab": (2, rows, 2), ".strtab": (3, b"\0" + text + b"\0", 0)})).symbols)
        # frame instructions: rules for many registers, remembered many times; a number without an end
        cfi = dbgelf.Cfi(dbgelf.Elf(data=FILES["x86_64"]))
        rules = b"".join(b"\x08" + bytes([128 | i & 127, 128 | i >> 7 & 127, i >> 14]) for i in range(20000))
        for code in (rules + b"\x0a" * 20000, b"\x08" + b"\x80" * (1 << 20)):
            ask(lambda: cfi._run(dbgelf.Cie(1, -8, 16, 0, False, (b"\x0c\x07\x08", False)), 0, 9, code, 5))
        # line tables: file names of no bytes, units that share a long range list, a small section that
        # says it is a large one
        ask(lambda: dbgelf.Elf(data=with_lines(files=b"\0\0\0" + b"\xff" * 8 + b"\x7f")).lines.at(0x1000))
        unit = block(struct.pack("<HIB", 4, 0, 8) + b"\1" + struct.pack("<IQI", 0, 0, 0))
        ranges = b"".join(u64s(16 * i + 16, 16 * i + 24) for i in range(50000)) + bytes(16)
        ask(lambda: dbgelf.Elf(data=with_lines(
            info=unit * 2000, abbrev=b"\1\x11\0\x10\x17\x11\1\x55\x17\0\0\0", debug_ranges=ranges)).lines.at(0x1000))
        bomb = struct.pack("<IIQQ", 1, 0, 1 << 28, 1) + zlib.compress(bytes(1 << 28), 1)[:1000]
        with self.assertRaises(dbgelf.Bad):
            dbgelf.Elf(data=compressed(with_lines(debug_str=bomb), ".debug_str")).section(".debug_str")


if __name__ == "__main__":
    unittest.main()
