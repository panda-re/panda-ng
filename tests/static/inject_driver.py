"""Offline tests of panda.inject's generator driver (python/core/pandare2/inject.py), no engine.

Run: python3 tests/static/inject_driver.py

The engine's next() is driven by hand: each step gives the previous call's value, as
panda_inject_service() would. Checks the calls it produces (numbers by ABI, arguments, nargs),
the values the generator sees (errno, 32-bit values), check=True, the fork refusal, replace=True, Touch,
ctx.alloc/ctx.read/ctx.write and the session's cleanup, and that the number table is current.
"""
import importlib.util
import subprocess
import sys
import threading
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

PANDA_TEST = dict(area="inject", tier="static", nix_check="inject-driver")

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "python/core/pandare2"

# pandare2.inject without pandare2/__init__ (which needs the native bindings)
pkg = types.ModuleType("injectpkg")
pkg.__path__ = [str(PKG)]
sys.modules["injectpkg"] = pkg
spec = importlib.util.spec_from_file_location("injectpkg.inject", PKG / "inject.py")
inject = importlib.util.module_from_spec(spec)
sys.modules["injectpkg.inject"] = inject
spec.loader.exec_module(inject)
N = inject.NUMBERS
CALL, DONE, AGAIN, FAIL = inject._CALL, inject._DONE, inject._AGAIN, inject._FAIL


class FakePanda:
    """The user read and write, over a dict of pages; misses until 'paged'"""

    def __init__(self):
        self.mem = {}
        self.missing = set()        # page addresses that fault until the task touches them
        self.readonly = set()       # page addresses a write faults on
        self.libpanda = SimpleNamespace(panda_guest_write_virt_user=self._write,
                                        panda_guest_read_virt_user=self._read)
        self.ffi = SimpleNamespace(from_buffer=lambda t, d: bytes(d), new=lambda t, n: bytearray(n),
                                   buffer=lambda b, n: b[:n])

    def _page(self, a):
        return a & ~0xfff

    def virtual_memory_read(self, cpu, addr, n):
        if any(self._page(a) in self.missing for a in range(addr, addr + n)):
            raise ValueError("unmapped")
        return bytes(self.mem.get(a, 0) for a in range(addr, addr + n))

    def _read(self, cpu, addr, buf, n):
        try:
            buf[:n] = self.virtual_memory_read(cpu, addr, n)
        except ValueError:
            return 3
        return 0

    def _write(self, cpu, addr, buf, n):
        if any(self._page(a) in self.missing | self.readonly for a in range(addr, addr + n)):
            return 3
        for i, b in enumerate(buf):
            self.mem[addr + i] = b
        return 0


class Driver:
    """Runs a session's _next by hand: step.calls > 0 after a call, its value in step.ret"""

    def __init__(self, gen, abi="x86_64", panda=None, held=None, inj=None):
        self.held = held                # a held session: (nr, args) of the task's own call
        self.panda = panda or FakePanda()
        self.inj = inj or SimpleNamespace(_panda=self.panda, _lock=threading.Lock(),
                                          page_in="auto", _populate={}, _page_size={})
        self.s = inject.Session(self.inj, gen)
        self.s.ctx = inject.Context(self.panda, self.s)
        self.abi = inject.ABIS.index(abi)
        self.calls = 0
        self.ret = 0

    def step(self, ret=None):
        """The next answer: (r, call); ret: the previous call's value"""
        if ret is not None:
            self.calls += 1
            self.ret = ret
        step = SimpleNamespace(id=1, abi=self.abi, calls=self.calls, ret=self.ret, touch=2**64 - 1,
                               held=int(self.held is not None), verdict=0, ret_value=0,
                               set_args=0, args=[0] * 6,
                               call=SimpleNamespace(nr=self.held[0] if self.held else 0,
                                                    args=list(self.held[1]) if self.held
                                                    else [0] * 6))
        call = SimpleNamespace(nr=0, args=[0] * 6, nargs=-1)
        r = self.s._next("cpu", step, call)
        if r == AGAIN:
            self.calls = 0          # the registers go back; a new round starts at 0
        return r, call, step


class Driving(unittest.TestCase):
    def test_numbers_and_values(self):
        seen = {}

        def gen(ctx):
            seen["pid"] = yield inject.syscall("getpid")
            seen["fd"] = yield inject.syscall("openat", -100, 0x1000, 0)
            seen["err"] = yield inject.syscall("openat", -100, 0x2000, 0)
            return "end"
        for abi in inject.ABIS:
            d = Driver(gen, abi)
            r, c, _ = d.step()
            self.assertEqual((r, c.nr, c.nargs), (CALL, N[abi]["getpid"][0], 0), abi)
            r, c, _ = d.step(41)
            self.assertEqual((r, c.nr, c.nargs), (CALL, N[abi]["openat"][0], 4), abi)
            self.assertEqual(c.args[0], 2**64 - 100)
            r, c, _ = d.step(3)
            r, c, _ = d.step(-2)
            self.assertEqual(r, DONE)
            self.assertEqual((seen["pid"], seen["fd"], seen["err"]), (41, 3, -2), abi)
            self.assertEqual(d.s.value, "end")

    def test_32bit_values_unsigned(self):
        def gen(ctx):
            return (yield inject.syscall("mmap2", 0, 4096, 3, 0x22, -1, 0))
        d = Driver(gen, "arm")
        d.step()
        r, _, _ = d.step(-0x48100000)       # 0xb7f00000, sign-extended by the engine
        self.assertEqual((r, d.s.value), (DONE, 0xb7f00000))

    def test_check_raises_in_generator(self):
        def gen(ctx):
            try:
                yield inject.syscall("openat", -100, 0, 0, check=True)
            except inject.InjectFailed as e:
                return e.errno
        d = Driver(gen)
        d.step()
        r, _, _ = d.step(-2)
        self.assertEqual((r, d.s.value), (DONE, 2))

    def test_fork_refused(self):
        def gen(ctx):
            try:
                yield inject.syscall("fork")
            except inject.InjectRefused:
                return "refused"
            return "forked"
        d = Driver(gen)
        r, _, _ = d.step()
        self.assertEqual((r, d.s.value), (DONE, "refused"))

    def test_noreturn_refused_without_replace(self):
        def gen(ctx):
            out = []
            for name in ("exit_group", "execve", "rt_sigreturn"):
                try:
                    yield inject.syscall(name, 0)
                    out.append("injected")
                except inject.InjectRefused as e:
                    out.append(e.status)
            return out
        d = Driver(gen)
        r, _, _ = d.step()
        self.assertEqual((r, d.s.value), (DONE, [inject.ENORETURN] * 3))

    def test_replace(self):
        """replace=True: exit/exit_group/execve(at) go out as REPLACE; sigreturn and calls that
        return stay refused; a failed execve returns to the generator; EXECED ends it"""
        REPLACE = inject._REPLACE
        seen = {}

        def gen(ctx):
            for name in ("rt_sigreturn", "getpid"):
                try:
                    yield inject.syscall(name, replace=True)
                except inject.InjectRefused as e:
                    seen[name] = e.status
            seen["fail"] = yield inject.syscall("execve", 0x1000, 0, 0, replace=True)
            try:
                yield inject.syscall("execve", 0x1000, 0, 0, replace=True)
            finally:
                seen["closed"] = True
        for abi in ("x86_64", "aarch64", "mips_o32"):
            seen.clear()
            d = Driver(gen, abi)
            r, c, _ = d.step()
            self.assertEqual((r, c.nr), (REPLACE, N[abi]["execve"][0]), abi)
            self.assertEqual((seen["rt_sigreturn"], seen["getpid"]),
                             (inject.ENORETURN, inject.EINVAL), abi)
            r, c, _ = d.step(-2)
            self.assertEqual((r, seen["fail"]), (REPLACE, -2), abi)
            d.s._finish(inject.EXECED)
            self.assertEqual((d.s.replaced, d.s.error, seen.get("closed")), ("execed", None, True))
            self.assertEqual(d.s.calls[-1].retval, 0)

        def ex(ctx):
            yield inject.syscall("exit_group", 3, replace=True)
            return "resumed"
        d = Driver(ex)
        r, c, _ = d.step()
        self.assertEqual((r, c.nr, c.args[0]), (REPLACE, N["x86_64"]["exit_group"][0], 3))
        d.s._finish(inject.EXITED)
        self.assertEqual((d.s.replaced, d.s.error, d.s.value), ("exited", None, None))

    def test_unknown_name(self):
        def gen(ctx):
            yield inject.syscall("no_such_call")
        d = Driver(gen)
        r, _, _ = d.step()
        self.assertEqual(r, FAIL)
        self.assertIsInstance(d.s.error, inject.InjectRefused)

    def test_hyde_syscall_object(self):
        sc = inject.Syscall("getuid")

        def gen(ctx):
            yield sc
        d = Driver(gen)
        d.step()
        d.step(1000)
        self.assertEqual(sc.retval, 1000)

    def test_touch_resumes_next_round(self):
        def gen(ctx):
            yield inject.Touch(0x5000)
            return (yield inject.syscall("getpid"))
        d = Driver(gen)
        r, _, step = d.step()
        self.assertEqual((r, step.touch), (AGAIN, 0x5000))
        r, c, _ = d.step()
        self.assertEqual((r, c.nr), (CALL, 39))
        r, _, _ = d.step(7)
        self.assertEqual((r, d.s.value), (DONE, 7))

    def test_alloc_read_write_and_cleanup(self):
        p = FakePanda()

        def gen(ctx):
            buf = yield from ctx.alloc(8192)
            yield from ctx.write(buf, b"hello")
            data = yield from ctx.read(buf, 5)
            try:                                        # not ctx.alloc's: never touched
                yield from ctx.read(0x7008, 4)
                outside = "read"
            except inject.InjectFailed as e:
                outside = e.errno
            try:                                        # ctx.alloc's second page
                other = yield from ctx.read(buf + 0x1008, 4)
            except inject.InjectFailed as e:
                other = e.errno
            return buf, data, outside, other
        for abi, flags, name, soft in (("x86_64", 0x8022, "mmap", False),
                                       ("mips_o32", 0x10802, "mmap2", True),
                                       ("mips_n64", 0x10802, "mmap", True),
                                       ("i386", 0x8022, "mmap2", False)):
            p.missing = {0x7000, 0x11000}
            d = Driver(gen, abi, panda=p)
            r, c, _ = d.step()
            self.assertEqual((r, c.nr, c.args[1], c.args[3]), (CALL, N[abi][name][0], 8192, flags),
                             abi)
            r, c, _ = d.step(0x10000)                      # mmap's address
            # 0x7000 isn't present: page-in by madvise(MADV_POPULATE_READ), which fails (ENOMEM)
            self.assertEqual((r, c.nr, c.args[0], c.args[1], c.args[2]),
                             (CALL, N[abi]["madvise"][0], 0x7000, 4096, 22), abi)
            r, c, _ = d.step(-12)
            if soft:
                # a software-refilled TLB: the task touches the alloc page first, then the read
                self.assertEqual((r, d.s._pending.addr), (AGAIN, 0x11008), abi)
                p.missing.discard(0x11000)
                r, c, _ = d.step()
            else:
                self.assertEqual((r, c.nr, c.args[0]), (CALL, N[abi]["madvise"][0], 0x11000), abi)
                r, c, _ = d.step(-12)
            # the cleanup: munmap of what alloc mapped, then done
            self.assertEqual((r, c.nr, c.args[0], c.args[1]), (CALL, N[abi]["munmap"][0], 0x10000,
                                                               8192), abi)
            r, _, _ = d.step(0)
            self.assertEqual(r, DONE, abi)
            self.assertEqual(d.s.value, (0x10000, b"hello", 14, bytes(4) if soft else 14), abi)

    def test_generator_exception_propagates(self):
        def gen(ctx):
            yield inject.syscall("getpid")
            raise KeyError("mine")
        d = Driver(gen)
        d.step()
        r, _, _ = d.step(1)
        self.assertEqual(r, FAIL)
        self.assertIsInstance(d.s.error, KeyError)

    def test_generator_exception_unmaps_allocs(self):
        def gen(ctx):
            yield from ctx.alloc(4096)
            raise inject.Decline()
        d = Driver(gen)
        d.step()
        r, c, _ = d.step(0x10000)
        self.assertEqual((r, c.nr, c.args[0]), (CALL, N["x86_64"]["munmap"][0], 0x10000))
        r, _, _ = d.step(0)
        self.assertEqual(r, FAIL)
        self.assertIsInstance(d.s.error, inject.Decline)

    def test_in_out_buffers(self):
        p = FakePanda()
        seen = {}

        def gen(ctx):
            out = inject.Out(8)
            io = inject.InOut(b"\x04\0\0\0")
            n = yield inject.syscall("read", 3, out, 8, check=True)
            seen["n"], seen["out"] = n, out.data
            fd = yield inject.syscall("openat", -100, inject.In("/etc/x"), 0)
            yield inject.syscall("getsockopt", fd, 1, 2, inject.Out(4), io)
            seen["io"] = io.data
            return fd
        d = Driver(gen, panda=p)
        r, c, _ = d.step()                                 # the scratch area
        self.assertEqual((r, c.nr, c.args[1]), (CALL, N["x86_64"]["mmap"][0], 16384))
        r, c, _ = d.step(0x20000)
        self.assertEqual((r, c.nr, c.args[:3]), (CALL, 0, [3, 0x20000, 8]))
        for i, b in enumerate(b"kernel!!"):                 # what the "kernel" wrote
            p.mem[0x20000 + i] = b
        r, c, _ = d.step(8)
        self.assertEqual(seen["out"], b"kernel!!")
        self.assertEqual((c.nr, c.args[1]), (N["x86_64"]["openat"][0], 0x20000))   # reused
        self.assertEqual(bytes(p.mem[0x20000 + i] for i in range(7)), b"/etc/x\0")
        r, c, _ = d.step(5)
        self.assertEqual(c.args[:5], [5, 1, 2, 0x20000, 0x20010])
        self.assertEqual(bytes(p.mem[0x20000 + i] for i in range(4)), bytes(4))     # Out: zeroed
        p.mem[0x20010] = 9
        r, c, _ = d.step(0)
        self.assertEqual(seen["io"], b"\x09\0\0\0")
        self.assertEqual((r, c.nr), (CALL, N["x86_64"]["munmap"][0]))           # cleanup
        r, _, _ = d.step(0)
        self.assertEqual((r, d.s.value), (DONE, 5))

    def test_read_and_write_file(self):
        p = FakePanda()
        reads = [b"hello ", b"world", b""]

        def gen(ctx):
            data = yield from ctx.read_file("/f")
            n = yield from ctx.write_file(b"/g", b"x" * 5000)
            try:
                yield from ctx.read_file("/missing")
            except inject.InjectFailed as e:
                return data, n, e.errno
        d = Driver(gen, "mips_o32", panda=p)
        r, c, _ = d.step()
        r, c, _ = d.step(0x30000)                          # the scratch area: openat
        nr = {k: v[0] for k, v in N["mips_o32"].items()}
        self.assertEqual((c.nr, c.args[0], c.args[2]), (nr["openat"], 2**64 - 100, 0))
        r, c, _ = d.step(3)
        while c.nr == nr["read"]:
            data = reads.pop(0)
            for i, b in enumerate(data):
                p.mem[c.args[1] + i] = b
            r, c, _ = d.step(len(data))
        self.assertEqual((c.nr, c.args[0]), (nr["close"], 3))
        r, c, _ = d.step(0)
        self.assertEqual((c.nr, c.args[2], c.args[3]), (nr["openat"], 0x301, 0o644))  # MIPS O_CREAT
        r, c, _ = d.step(4)
        sizes = []
        while c.nr == nr["write"]:
            sizes.append(c.args[2])
            r, c, _ = d.step(c.args[2])
        self.assertEqual((sizes, c.nr), ([4096, 904], nr["close"]))
        r, c, _ = d.step(0)
        r, c, _ = d.step(-2)                                # the missing file
        r, c, _ = d.step(0)                                 # munmap
        self.assertEqual(r, DONE)
        self.assertEqual(d.s.value, (b"hello world", 5000, 2))


class PagingIn(unittest.TestCase):
    """ctx.read/ctx.write on a page that isn't present: a call in the task pages it in"""

    def run_gen(self, gen, answers, abi="x86_64", panda=None, inj=None):
        """Drives gen; answers(call) -> the call's value (and may page things in); returns
        the driver and the calls made (nr, args)"""
        d = Driver(gen, abi, panda=panda, inj=inj)
        made = []
        r, c, _ = d.step()
        while r in (CALL, AGAIN):
            if r == AGAIN:
                made.append(("touch", d.s._pending.addr))
                answers(("touch", d.s._pending.addr))
                r, c, _ = d.step()
                continue
            made.append((c.nr, list(c.args)))
            r, c, _ = d.step(answers((c.nr, list(c.args))))
        return d, made, r

    def test_madvise_whole_range_once(self):
        p = FakePanda()
        p.missing = {0x7000, 0x8000, 0x9000}
        p.mem.update({0x7ffe: 1, 0x8000: 2})

        def gen(ctx):
            return (yield from ctx.read(0x7ffe, 0x1002))

        def answers(c):
            if c[0] == N["x86_64"]["madvise"][0]:
                p.missing -= {0x7000, 0x8000}
                return 0
        d, made, r = self.run_gen(gen, answers, panda=p)
        self.assertEqual(made, [(28, [0x7000, 0x2000, 22, 0, 0, 0])])
        self.assertEqual((r, d.s.value[:3]), (DONE, b"\x01\x00\x02"))
        self.assertEqual(d.s.page_ins, [(0x7000, False, "madvise", 0)])

    def test_write_populates_writable_and_respects_readonly(self):
        for abi in ("x86_64", "aarch64", "mips_o32"):
            p = FakePanda()
            p.missing = {0x7000}
            p.readonly = {0x9000}
            mad = N[abi]["madvise"][0]

            def gen(ctx):
                yield from ctx.write(0x7010, b"ab")
                try:
                    yield from ctx.write(0x9000, b"x")
                    return "wrote"
                except inject.InjectFailed as e:
                    return e.errno

            def answers(c):
                if c[0] == mad and c[1][0] == 0x7000:
                    p.missing.discard(0x7000)
                    return 0
                if c[0] == mad and c[1][1] == 0:
                    return 0            # the probe: the kernel has MADV_POPULATE_*
                return -22              # a read-only mapping
            d, made, r = self.run_gen(gen, answers, abi, panda=p)
            self.assertEqual(made, [(mad, [0x7000, 4096, 23, 0, 0, 0]),
                                    (mad, [0x9000, 4096, 23, 0, 0, 0]),
                                    (mad, [0x1000, 0, 0, 0, 0, 0]),     # 4 KiB pages
                                    (mad, [0x9000, 0, 22, 0, 0, 0])], abi)
            self.assertEqual((r, d.s.value, p.mem[0x7010], p.mem[0x7011]), (DONE, 14, 97, 98),
                             abi)
            self.assertNotIn(0x9000, p.mem)
            self.assertEqual((d.inj._populate, d.inj._page_size), ({abi: True}, {abi: 4096}))

    def test_old_kernel_falls_back_once_per_abi(self):
        p = FakePanda()
        p.missing = {0x7000, 0x8000, 0xa000}
        p.mem[0x8004] = 9
        inj = SimpleNamespace(_panda=p, _lock=threading.Lock(), page_in="auto", _populate={},
                              _page_size={})

        def gen(ctx):
            a = yield from ctx.read(0x7000, 4)
            yield from ctx.write(0x8000, b"zz")
            try:
                yield from ctx.read(0xa000, 1)      # a hole: EFAULT, no touch
            except inject.InjectFailed as e:
                return a, e.errno

        def answers(c):
            nr, args = c
            if nr == 28 and args[1:3] == [0, 0]:
                return 0 if args[0] % 4096 == 0 else -22    # the page-size probe
            if nr == 28:
                return -22                          # madvise: unknown advice (< 5.14)
            if nr == 269 and args[1] != 0xa000:     # faccessat
                p.missing.discard(args[1])
                return -2
            if nr == 269:
                return -14
            if nr == 202:                           # futex: add 0 -> write fault
                self.assertEqual(args, [0x8000, 133, 0, 0, 0x8000, 0x1f000000])
                p.missing.discard(args[0])
                return -38
        d, made, r = self.run_gen(gen, answers, panda=p, inj=inj)
        self.assertEqual([m[0] for m in made], [28, 28, 28, 269, 202, 269])
        self.assertEqual(made[1][1][:3], [0x1000, 0, 0])
        self.assertEqual(made[2][1][:3], [0x7000, 0, 22])
        self.assertEqual((r, d.s.value), (DONE, (bytes(4), 14)))
        self.assertEqual((p.mem[0x8000], p.mem[0x8001], p.mem[0x8004]), (0x7a, 0x7a, 9))
        self.assertEqual(inj._populate, {"x86_64": False})
        self.assertEqual([x[2] for x in d.s.page_ins], ["faccessat", "futex", "faccessat"])
        # a second session: no madvise any more
        d, made, r = self.run_gen(lambda ctx: ctx.read(0xa000, 1), answers, panda=p, inj=inj)
        self.assertEqual([m[0] for m in made], [269])

    def test_fallback_futex_readonly_and_owned_scratch(self):
        p = FakePanda()
        inj = SimpleNamespace(_panda=p, _lock=threading.Lock(), page_in="fallback", _populate={},
                              _page_size={})

        def gen(ctx):
            buf = yield from ctx.alloc(4096)
            p.missing.add(buf)          # swapped out, say
            p.readonly.add(0x9000)
            out = []
            for a in (0x9000, buf + 8):
                try:
                    yield from ctx.write(a, b"q")
                    out.append("ok")
                except inject.InjectFailed as e:
                    out.append(e.errno)
            return out
        t = N["mips_o32"]

        def answers(c):
            nr, args = c
            if nr == t["mmap2"][0]:
                return 0x10000
            if nr in (t["futex_time32"][0], t["futex"][0]):
                return -14 if args[0] == 0x9000 else -89        # ENOSYS: no change
            if nr == t["getrandom"][0]:
                self.assertEqual(args[:3], [0x10008, 1, 1])
                p.missing.discard(0x10000)
                return 1
            return 0
        d, made, r = self.run_gen(gen, answers, "mips_o32", panda=p, inj=inj)
        nrs = [m[0] for m in made]
        # the alloc page: the task touches it first (a TLB refill), then the page-in
        self.assertEqual(nrs, [t["mmap2"][0], t["futex_time32"][0]] + ["touch"] * 4 +
                         [t["futex_time32"][0], t["futex"][0], t["getrandom"][0],
                          t["munmap"][0]])
        self.assertEqual((r, d.s.value), (DONE, [14, "ok"]))

    def test_soft_tlb_touch_after_page_in(self):
        p = FakePanda()
        p.missing = {0x7000}
        state = {"tlb": False}

        def answers(c):
            if c[0] == "touch":
                p.missing.discard(0x7000)       # the task's own access: a TLB refill
                return None
            return 0                            # madvise: paged in, the TLB still misses
        d, made, r = self.run_gen(lambda ctx: ctx.read(0x7000, 2), answers, "mips_o32",
                                  panda=p)
        self.assertEqual([m[0] for m in made], [N["mips_o32"]["madvise"][0], "touch"])
        self.assertEqual((r, d.s.value), (DONE, bytes(2)))
        # no page-in on a hole: no touch either
        p.missing = {0x7000}
        d, made, r = self.run_gen(lambda ctx: ctx.read(0x7000, 2), lambda c: -12, "mips_o32",
                                  panda=p)
        self.assertEqual([m[0] for m in made], [N["mips_o32"]["madvise"][0]])

    def test_bigger_pages(self):
        """64 KiB pages (ppc64, say): an unaligned madvise's -EINVAL asks the page size once,
        and from then on page-ins and chunks use it"""
        PG = 0x10000
        p = FakePanda()
        p.missing = {a for a in range(0x10000, 0x40000, 0x1000)}
        p.mem.update({0x17000: 5, 0x30000: 6})
        mad = N["ppc64"]["madvise"][0]

        def answers(c):
            nr, args = c
            if nr != mad:
                return -38
            if args[0] % PG:
                return -22
            if args[1] == 0:
                return 0
            p.missing -= set(range(args[0], args[0] + args[1], 0x1000))
            return 0

        def gen(ctx):
            a = yield from ctx.read(0x17000, 1)
            yield from ctx.write(0x30000, b"w")
            return a, ctx.page_size
        d, made, r = self.run_gen(gen, answers, "ppc64", panda=p)
        self.assertEqual([m[1][:3] for m in made],
                         [[0x17000, 0x1000, 22], [0x1000, 0, 0], [0x2000, 0, 0], [0x4000, 0, 0],
                          [0x8000, 0, 0], [0x10000, 0, 0], [0x10000, PG, 22],
                          [0x30000, PG, 23]])
        self.assertEqual((r, d.s.value), (DONE, (b"\x05", PG)))
        self.assertEqual(d.s.page_ins, [(0x10000, False, "madvise", 0),
                                        (0x30000, True, "madvise", 0)])
        self.assertEqual(p.mem[0x30000], ord("w"))
        # an aligned start: the kernel never asked (4 KiB assumed; nothing differs)
        p.missing = {0x50000}
        d, made, r = self.run_gen(lambda ctx: ctx.read(0x50000, 2), answers, "aarch64", panda=p)
        self.assertEqual([m[1][:3] for m in made], [[0x50000, 0x1000, 22]])
        self.assertEqual(d.inj._page_size, {})

    def test_page_size_probe_refused(self):
        """An empty madvise that doesn't answer (filtered): the ABI's usual page size"""
        p = FakePanda()
        p.missing = {0x7000}
        mad = N["loongarch64"]["madvise"][0]

        def answers(c):
            nr, args = c
            if nr == mad and args[1:3] == [0, 0]:
                return -1                           # EPERM
            if nr == mad and args[0] % 0x4000 == 0:
                p.missing.discard(0x7000)
                return 0
            return -22 if nr == mad else 0
        d, made, r = self.run_gen(lambda ctx: ctx.read(0x7000, 2), answers, "loongarch64",
                                  panda=p)
        self.assertEqual([m[1][:3] for m in made if m[0] != "touch"],
                         [[0x7000, 0x1000, 22], [0x1000, 0, 0], [0x4000, 0x4000, 22]])
        self.assertEqual((r, d.inj._page_size), (DONE, {"loongarch64": 0x4000}))

    def test_off(self):
        p = FakePanda()
        p.missing = {0x7000}
        inj = SimpleNamespace(_panda=p, _lock=threading.Lock(), page_in=None, _populate={},
                              _page_size={})

        def gen(ctx):
            try:
                yield from ctx.read(0x7000, 1)
            except inject.InjectFailed as e:
                return e.errno
        d, made, r = self.run_gen(gen, lambda c: 0, panda=p, inj=inj)
        self.assertEqual((made, d.s.value), ([], 14))


class Holding(unittest.TestCase):
    """A held session's verdict for the task's own call"""
    READ = N["x86_64"]["read"][0]

    def test_resume_by_default(self):
        seen = {}

        def gen(ctx):
            seen["call"] = (ctx.call.name, ctx.call.args[:3])
            yield inject.syscall("getpid")
        d = Driver(gen, held=(self.READ, [3, 0x1000, 64, 0, 0, 0]))
        r, c, st = d.step()
        self.assertEqual((r, c.nr), (CALL, N["x86_64"]["getpid"][0]))
        r, c, st = d.step(42)
        self.assertEqual((r, st.verdict, st.set_args), (DONE, 0, 0))
        self.assertEqual(seen["call"], ("read", [3, 0x1000, 64]))

    def test_set_arg_and_skip(self):
        def resume(ctx):
            ctx.set_arg(2, 5)
            ctx.set_arg(0, -1)
            return
            yield
        r, _, st = Driver(resume, held=(self.READ, [3, 0x1000, 64, 0, 0, 0])).step()
        self.assertEqual((r, st.verdict, st.set_args, st.args[2], st.args[0]),
                         (DONE, 0, 0b101, 5, 2**64 - 1))

        def skip(ctx):
            ctx.skip(-13)
            return
            yield
        d = Driver(skip, held=(self.READ, [3, 0x1000, 64, 0, 0, 0]))
        r, _, st = d.step()
        self.assertEqual((r, st.verdict, st.ret_value, d.s.skipped), (DONE, 1, -13, -13))

    def test_finish_with_original(self):
        def gen(ctx):
            ctx.set_arg(2, 10)
            ret = yield ctx.original()
            ctx.skip(ret)
        d = Driver(gen, held=(self.READ, [3, 0x1000, 64, 0, 0, 0]))
        r, c, _ = d.step()
        self.assertEqual((r, c.nr, list(c.args[:3])), (CALL, self.READ, [3, 0x1000, 10]))
        r, _, st = d.step(7)
        self.assertEqual((r, st.verdict, st.ret_value), (DONE, 1, 7))

    def test_failure_resumes(self):
        def gen(ctx):
            ctx.skip(0)
            raise ValueError("x")
            yield
        r, _, st = Driver(gen, held=(self.READ, [0] * 6)).step()
        self.assertEqual((r, st.verdict), (FAIL, 0))

    def test_not_held(self):
        def gen(ctx):
            ctx.skip(0)
            yield
        d = Driver(gen)
        r, _, _ = d.step()
        self.assertEqual(r, FAIL)
        self.assertIsInstance(d.s.error, RuntimeError)


class Coopting(unittest.TestCase):
    """coopt's matching and retries, with a fake panda.inject"""

    class FakeInject(inject.Inject):
        """Sessions are recorded, not submitted"""

        def __call__(self, gen, timeout=None, **target):
            s = inject.Session(self, gen)
            self.subs.append((s, target))
            return s

        def hold(self, gen, cpu, timeout=None):
            s = inject.Session(self, gen)
            self.subs.append((s, "held"))
            return s

        def _subscribe(self):
            if bool(self._coopts) != self._entry_on:
                self._entry_on = bool(self._coopts)
                self.toggles += 1

        def abi(self, cpu):
            return cpu[0]

    def make(self, match, predicate=None, before_syscall=False, state=1):
        lib = SimpleNamespace(panda_inject_entry_state=lambda: self.state)
        self.state = state
        panda = SimpleNamespace(_needs_engine=lambda w: None, plugins={"syscalls2": 1},
                                libpanda=lib, task_key=lambda cpu: ("word", cpu[1]))
        inj = self.FakeInject(panda)
        inj.subs = []
        inj.toggles = 0
        c = inj.coopt(match, lambda ctx: iter(()), predicate=predicate,
                      before_syscall=before_syscall)
        return inj, c, inj.subs

    def test_hold_at_entry(self):
        inj, c, subs = self.make(None, before_syscall=None)     # any call: held by default
        self.assertTrue(c.before_syscall and inj._entry_on)
        self.state = 2                                          # a resumed call: not again
        self.entry(inj, "x86_64", 5, 0, subs)
        self.assertEqual(subs, [])
        self.state = 1
        self.entry(inj, "x86_64", 5, 0, subs)
        self.assertEqual(subs[0][1], "held")
        subs[0][0]._finish(inject.OK)
        self.assertEqual((c.over, inj._entry_on, inj.toggles), (True, False, 2))
        inj2, c2, _ = self.make("read")
        self.assertFalse(c2.before_syscall)                    # named calls: after, by default
        # a site that can't hold (AArch32 SVC, x86 INT 0x80): the default runs after the call
        # there, before_syscall=True waits for an entry that can be held
        inj3, c3, subs3 = self.make(None, before_syscall=None, state=0)
        self.entry(inj3, "arm", 5, 0, subs3)
        self.assertEqual(subs3[0][1], {"task": 5})
        inj4, c4, subs4 = self.make(None, before_syscall=True, state=0)
        self.entry(inj4, "arm", 5, 0, subs4)
        self.assertEqual(subs4, [])

    def entry(self, inj, abi, task, callno, subs):
        inj._coopt_entry((abi, task), 0, callno)

    def test_name_per_abi_and_predicate(self):
        inj, c, subs = self.make("getdents64", predicate=lambda cpu, n: cpu[1] != 7)
        self.entry(inj, "x86_64", 5, N["x86_64"]["read"][0], subs)
        self.entry(inj, "x86_64", 7, N["x86_64"]["getdents64"][0], subs)
        self.assertEqual(subs, [])
        self.entry(inj, "aarch64", 5, N["aarch64"]["getdents64"][0], subs)
        self.assertEqual((len(subs), subs[0][1], c.tries), (1, dict(task=5), 1))
        self.entry(inj, "aarch64", 6, N["aarch64"]["getdents64"][0], subs)
        self.assertEqual(len(subs), 1)                      # one task at a time

    def test_decline_then_done(self):
        inj, c, subs = self.make(None)
        self.entry(inj, "x86_64", 5, 0, subs)
        s = subs[-1][0]
        s.error = inject.Decline()
        s._finish(inject.EFAILED)
        self.entry(inj, "x86_64", 5, 0, subs)              # declined: not again
        self.assertEqual(len(subs), 1)
        self.entry(inj, "x86_64", 9, 0, subs)
        s = subs[-1][0]
        s.value = "ps"
        s._finish(inject.OK)
        self.assertEqual((c.over, c.value, c.error, c.tries), (True, "ps", None, 2))
        self.assertEqual(inj._coopts, [])

    def test_table_current(self):
        r = subprocess.run([sys.executable, str(ROOT / "plugins/syscalls2/scripts/gen_inject_numbers.py"),
                            "--check"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
