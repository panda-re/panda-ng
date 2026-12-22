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
import types
import unittest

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


if __name__ == "__main__":
    unittest.main()
