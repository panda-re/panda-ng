'''
System calls injected into a guest task: ``panda.inject``.

A generator chooses the calls; the engine has the task make them, one at a time, at its next
user-mode boundary, and then puts the task's registers back (``panda/inject.h``)::

    from pandare2.inject import syscall

    def demo(ctx):
        pid = yield syscall("getpid")
        buf = yield from ctx.alloc(4096)
        yield from ctx.write(buf, b"/etc/hostname\\0")
        fd = yield syscall("openat", -100, buf, 0, check=True)
        n = yield syscall("read", fd, buf, 256)
        data = yield from ctx.read(buf, n)
        yield syscall("close", fd)
        return pid, data

    s = panda.inject(demo, asid=asid)        # any callback, the main loop or another thread
    s.done(lambda result, err: print(result, err))
    pid, data = s.result(timeout=30)         # off the vCPU threads (a queue_blocking function)

``yield syscall(...)`` evaluates to the call's value: a negative errno on failure, otherwise the
value as an unsigned number of the task's word size; with ``check=True`` a failure raises
:class:`InjectFailed` in the generator instead. ``yield Syscall("getpid")`` is the same call as an
object: its ``retval`` is set when it is back.

Arguments that point at memory can be given as buffers, copied through a scratch area the session
maps in the task (``ctx.alloc``, reused by the session's later calls)::

    from pandare2.inject import syscall, In, Out

    fd = yield syscall("openat", -100, In("/etc/hostname"), 0, check=True)  # str: NUL added
    n = yield syscall("read", fd, out := Out(256))      # out.data: the 256 bytes, after the call
    name = out.data[:n]

``In(data)`` is copied in before the call, ``Out(size)`` (zeroed) copied out after it, and
``InOut(data)`` both. ``data = yield from ctx.read_file(path)`` and
``yield from ctx.write_file(path, data)`` are built on them.

``panda.inject.coopt(match, gen)`` borrows the next task whose system-call entry matches (a call
name or number, a list of them, or None for any; ``predicate=`` narrows it) and runs ``gen`` in it
at that task's next user-mode boundary, after the matched call. Raising :class:`Decline` in the
generator gives the task back untouched (but for the calls already made) and waits for another
one. The idea and the two examples built on it (``python/examples/inject_ps.py``,
``inject_pwreset.py``) are from HyDE (Fasano et al., ACSAC '24).

Between calls the generator runs on the vCPU's thread with the task current: ``ctx.read`` and
``ctx.write`` reach its memory (``yield from``), with the task's own permissions. A page the task
doesn't have present (never touched, dropped, or for a write, copy-on-write) is paged in by a call
the task makes, and the access retried; only a fault costs anything:

- ``madvise(MADV_POPULATE_READ/WRITE)`` (Linux 5.14+), over the rest of the access at once. On an
  older kernel the first ``-EINVAL`` is told apart from a refusal by an empty ``madvise``, and the
  answer kept per ABI. Pages are taken to be 4 KiB until a ``madvise`` is refused for its start;
  then empty ``madvise`` calls at 4 KiB, 8 KiB, ... find the kernel's page size (16 KiB on
  LoongArch, 64 KiB on many PowerPC and some arm64 kernels), kept per ABI (``ctx.page_size``);
- before 5.14 (or with ``panda.inject.page_in = "fallback"``): for a read, ``faccessat`` on the
  page (the kernel reads a path from it; nothing changes); for a write, ``futex(FUTEX_WAKE_OP)``
  adding 0 to the page's first word, atomically, through a write fault (the contents stay as
  they are; an unknown comparison ends it before any waiter is woken). In a ``ctx.alloc`` range
  of the session's own, ``getrandom`` over the bytes about to be written is the last resort.

A page the task couldn't access that way (no mapping, a read-only page for a write) still raises
:class:`InjectFailed` with errno 14 (EFAULT), and is never written. ``panda.inject.page_in =
None`` turns page-in off; ``session.page_ins`` lists the pages paged in (page, write, call,
value). Where the guest's kernel refills the TLB itself (MIPS, LoongArch, PowerPC), a page the
debug walk misses after that (or in a ``ctx.alloc`` range) is first accessed by the task itself
(``Touch``). The registers the generator sees through ``ctx.cpu`` are the injected call's, not
the task's: read what you need before ``panda.inject``.

Refused: record/replay (:class:`InjectRefused`; starting a recording is refused while a session
is running), KVM, targets without an injector, ``fork``/``vfork``/``clone``/``clone3`` (the child
would come back with the injected registers), and ``exit``/``exit_group``/``execve``/``execveat``/
``sigreturn``/``rt_sigreturn`` (they don't return to the call). The engine refuses those by number,
however encoded; the generator gets :class:`InjectRefused` when it names one.

Replacing the task's continuation: ``yield syscall("exit_group", 3, replace=True)`` (or
``exit``, ``execve``, ``execveat``) changes the guest's execution flow. The task does not go back
to what it was doing, and its saved registers are dropped:

- ``exit``/``exit_group``: the session ends as the call goes out; ``session.replaced`` is
  ``"exited"`` and the generator is closed (it never resumes).
- ``execve``/``execveat`` that succeed: the session ends when the task is first seen in its new
  image; ``session.replaced`` is ``"execed"``. One that fails returns to the generator like any
  call (its -errno, or :class:`InjectFailed` with ``check=True``), and the session goes on with
  the registers put back at its end. ``execve`` needs the task's key (syscalls2 loaded with a task
  locator): otherwise it is refused.
- ``sigreturn``/``rt_sigreturn`` stay refused: they would load every register from a signal frame
  at the task's own stack pointer, where none is.

``ctx.alloc`` ranges are not unmapped after a replacement: the image goes with them, except after
a plain ``exit`` of one thread of several (``ctx.free`` them first).

Holding a task at its own system call (``panda.inject.hold`` from a syscalls2 entry callback, or
``coopt(..., before_syscall=True)``): the call does not enter the kernel yet; the generator runs
first, with ``ctx.call`` the held call (``nr``, ``name``, ``args``). At its end the call goes on:
as it was, with the arguments ``ctx.set_arg(i, value)`` set, or not at all with
``ctx.skip(value)`` (the task continues after its trap with that value, -errno for an error).
HyDE's "finish with the task's own call" is ``ret = yield ctx.original(); ctx.skip(ret)``.
A call made after its hold is delivered again to syscalls2's entry callbacks; there
``panda.inject.entry_resumed()`` is True. A generator that fails resumes the call as it was.
``panda.inject.skip(cpu, value)`` and ``panda.inject.set_args(cpu, {i: value})`` do the same
without a generator.
'''

import threading

from .inject_numbers import ABIS, NUMBERS

# PandaInjectStatus
OK, QUEUED, ETIMEDOUT, ECANCELED, ERECORD, EACCEL, EARCH, EINVAL, EBUSY, EABANDONED, EFAILED, \
    EFORK, ENORETURN = 0, 1, -2, -3, -4, -5, -6, -7, -8, -9, -10, -11, -12
ENOTHERE, ERESUMED = -13, -14   # panda.inject.hold: not at a holdable entry; a resumed call
_RESUME, _SKIP = 0, 1           # a held session's verdict
EXITED, EXECED = 2, 3       # replace=True: the thread exited, or runs a new image
# next()'s answers
_DONE, _CALL, _AGAIN, _FAIL, _REPLACE = 0, 1, 2, 3, 4
TARGET_ASID, TARGET_TASK = 0, 1

# 32-bit ABIs: values come back as their low 32 bits
_BITS = {"i386": 32, "arm": 32, "mips_o32": 32, "ppc": 32, "riscv32": 32}
# fork-like calls: refused (the child returns with the injected registers); the engine refuses
# them by number too
_FORKS = {"fork", "vfork", "clone", "clone3"}
# calls that don't return to the session
_NORETURN = {"exit", "exit_group", "execve", "execveat", "sigreturn", "rt_sigreturn"}
# of those, the calls replace=True allows
_REPLACEABLE = {"exit", "exit_group", "execve", "execveat"}
# ABIs whose kernel refills the TLB (or hash table) itself: a page table entry can be present
# while the debug walk misses it, until the task touches the page
_SOFT_TLB = {"mips_o32", "mips_n64", "loongarch64", "ppc", "ppc64"}

PROT_READ, PROT_WRITE = 1, 2
# page-in (Context._page_in): madvise advice (5.14; the same on every ABI here), errnos that are
# the same on every ABI here, and FUTEX_WAKE_OP's operation "add 0, then compare with an unknown
# comparison" (FUTEX_OP_ADD << 28 | 15 << 24)
MADV_NORMAL, MADV_POPULATE_READ, MADV_POPULATE_WRITE = 0, 22, 23
EINTR, EFAULT, EINVAL = 4, 14, 22
FUTEX_WAKE_OP, FUTEX_PRIVATE_FLAG, FUTEX_OP_ADD_ZERO = 5, 128, 0x1f000000
# page sizes: the smallest any ABI here has (assumed until a page-in needs the kernel's), and the
# usual one per ABI where an empty madvise doesn't tell
PAGE_MIN = 4096
_PAGE_DEFAULT = {"loongarch64": 16384}


class InjectError(RuntimeError):
    '''A session that did not complete'''

    def __init__(self, what, status=None, reason=None):
        self.status = status
        self.reason = reason
        super().__init__(f"{what}: {reason}" if reason else what)


class InjectRefused(InjectError, PermissionError):
    '''Refused: record/replay, KVM, no injector, a fork-like call'''


class InjectTimeout(InjectError, TimeoutError):
    '''The target did not run in user mode in time'''


class InjectCancelled(InjectError):
    '''Cancelled, or a snapshot load or reset came first'''


class InjectAbandoned(InjectError):
    '''The thread came back from a call somewhere else (a signal handler longjmp'd, rseq)'''


class InjectFailed(InjectError, OSError):
    '''A call made with ``check=True`` failed: ``errno`` is the guest's'''

    def __init__(self, call, errno):
        RuntimeError.__init__(self, f"{call} failed: errno {errno}")
        self.errno = errno
        self.status = None
        self.reason = None
        self.call = call


_CLASS = {ETIMEDOUT: InjectTimeout, ECANCELED: InjectCancelled, EABANDONED: InjectAbandoned}


class Syscall:
    '''A call to inject: ``yield Syscall("getpid")``; ``retval`` is set when it is back'''

    def __init__(self, name, args=None, signed=False, check=False, replace=False):
        self.name = name
        self.args = list(args or [])
        self.signed = signed
        self.check = check
        self.replace = replace
        self.retval = None

    def __repr__(self):
        r = f"{self.name}({', '.join(hex(a) if isinstance(a, int) else repr(a) for a in self.args)})"
        return r if self.retval is None else f"{r} = {self.retval}"


def syscall(name, *args, check=False, replace=False):
    '''``yield syscall("openat", -100, path, 0)``: the call's value (``check``: raise on failure).

    ``replace=True``: exit, exit_group, execve or execveat as the task's last act, replacing what
    it was doing (its registers are not put back; see the module's documentation).'''
    return Syscall(name, args, check=check, replace=replace)


class Touch:
    '''``yield Touch(addr, write=False)``: the task reads (or writes) ``addr`` itself, with its
    registers back, and the generator resumes at a later boundary. A fault there is the task's
    own: an address the task has no mapping for gets it a SIGSEGV. ``ctx.read`` and ``ctx.write``
    use it only for ``ctx.alloc`` ranges, where the guest's kernel refills the TLB itself.'''

    def __init__(self, addr, write=False):
        self.addr = addr
        self.write = write


class In:
    '''An argument copied into the session's scratch area before the call: its address goes
    in the register. ``str`` gets a NUL added.'''

    copy_in, copy_out = True, False

    def __init__(self, data):
        self.data = data.encode() + b"\0" if isinstance(data, str) else bytes(data)
        self.size = len(self.data)
        self.addr = None

    def __repr__(self):
        return f"{type(self).__name__}({self.data[:32]!r}{'...' if self.size > 32 else ''})"


class Out(In):
    '''``size`` bytes of the scratch area, zeroed before the call; ``data`` holds them after it'''

    copy_in, copy_out = False, True

    def __init__(self, size):
        self.size = int(size)
        self.data = None
        self.addr = None

    def __repr__(self):
        return f"Out({self.size})"


class InOut(In):
    '''Copied in before the call and out after it (``data``)'''

    copy_in, copy_out = True, True


class Decline(Exception):
    '''Raised in a ``coopt`` generator: not this task; the session ends and the next matching
    task gets a new generator'''


# open(2) flags: O_CREAT differs on MIPS; AT_FDCWD and O_TRUNC are the same everywhere
AT_FDCWD, O_RDONLY, O_WRONLY, O_TRUNC = -100, 0, 1, 0o1000


class HeldCall:
    '''The task's own call in a held session: ``nr``, ``name`` (or None), ``args`` (6)'''

    def __init__(self, nr, args, abi):
        self.nr = nr
        self.args = list(args)
        self.name = _NAMES.get(abi, {}).get(nr)

    def __repr__(self):
        return f"HeldCall({self.name or self.nr}, {[hex(a) for a in self.args]})"


def _names(abi):
    t = NUMBERS.get(abi, {})
    return {e[0]: n for n, e in t.items()}


_NAMES = {a: _names(a) for a in ABIS}


class Context:
    '''What a session's generator gets: the task's vCPU, ABI and memory helpers'''

    def __init__(self, panda, session):
        self.panda = panda
        self.session = session
        self.cpu = None
        self.abi = None             # "x86_64", "i386", "aarch64", "arm", "mips_o32", ...
        self._allocs = []
        self._scratch = None        # (address, size): In/Out arguments
        self.call = None            # a held session: the task's own call (HeldCall)
        self._skip = None           # ctx.skip's value
        self._set = {}              # ctx.set_arg's

    def set_arg(self, i, value):
        '''A held session: argument ``i`` (0-5) of the task's own call, when it is made'''
        if self.call is None:
            raise RuntimeError("ctx.set_arg: not a held session (panda.inject.hold, "
                               "coopt(before_syscall=True))")
        if not 0 <= i < 6:
            raise IndexError(f"ctx.set_arg: argument {i}")
        self._set[i] = int(value) & ((1 << 64) - 1)
        self.call.args[i] = int(value)

    def skip(self, value):
        '''A held session: the task's own call is not made; it returns ``value`` (-errno: an
        error) when the generator ends'''
        if self.call is None:
            raise RuntimeError("ctx.skip: not a held session")
        self._skip = int(value)

    def resume(self):
        '''A held session: make the task's own call after all (undo ``ctx.skip``)'''
        self._skip = None

    def original(self):
        '''A held session: the task's own call (with ``ctx.set_arg``'s), as a call to yield:
        ``ret = yield ctx.original()``. Then ``ctx.skip(ret)`` finishes with its value.'''
        if self.call is None:
            raise RuntimeError("ctx.original: not a held session")
        return Syscall(self.call.nr, list(self.call.args))

    @property
    def bits(self):
        return _BITS.get(self.abi, 64)

    @property
    def byteorder(self):
        '''The task's byte order, "little" or "big": a little-endian PowerPC guest's is little
        (MSR[LE]), though ``panda.endianness`` (the target's) is big'''
        if self.abi in ("ppc", "ppc64") and self.cpu is not None:
            return "little" if self.panda.arch.get_reg(self.cpu, "MSR") & 1 else "big"
        return self.panda.endianness

    def number(self, name):
        '''A call's number for the task's ABI, or None'''
        e = NUMBERS[self.abi].get(name)
        return e[0] if e else None

    def _direct_read(self, addr, n):
        ffi, C = self.panda.ffi, self.panda.libpanda
        buf = ffi.new("uint8_t[]", n)
        if C.panda_guest_read_virt_user(self.cpu, addr, buf, n) != 0:
            return None
        return bytes(ffi.buffer(buf, n))

    def _direct_write(self, addr, data):
        ffi, C = self.panda.ffi, self.panda.libpanda
        buf = ffi.from_buffer("uint8_t[]", data)
        return C.panda_guest_write_virt_user(self.cpu, addr, buf, len(data)) == 0

    def _may_touch(self, addr, n):
        '''Whether the task may access [addr, addr + n) itself: only where its kernel refills the
        TLB, and only in what ctx.alloc mapped (an address with no mapping would kill the task)'''
        return self.abi in _SOFT_TLB and self._owned(addr, n)

    def _owned(self, addr, n):
        return any(a <= addr and addr + n <= a + size for a, size in self._allocs)

    @property
    def page_size(self):
        '''The task's page size as known so far: the kernel's, once a page-in had to ask (a
        madvise refused its start), else 4096, which every larger page size is a multiple of'''
        return self.session._inject._page_size.get(self.abi, PAGE_MIN)

    def _probe_page_size(self):
        '''The kernel's page size, from empty madvise calls (which only check that the start is
        page aligned) at 4 KiB, 8 KiB, ... 1 MiB; kept per ABI'''
        size = _PAGE_DEFAULT.get(self.abi, PAGE_MIN)
        for shift in range(12, 21):
            r = yield from self._call("madvise", 1 << shift, 0, MADV_NORMAL)
            if r == 0:
                size = 1 << shift
                break
            if r != -EINVAL:
                break               # no answer (filtered, say): the ABI's usual size
        self.session._inject._page_size[self.abi] = size
        return size

    def _pages(self, addr, n):
        '''(address, length) of each page-bounded piece of [addr, addr + n)'''
        while n > 0:
            pg = self.page_size
            k = min(n, pg - (addr & (pg - 1)))
            yield addr, k
            addr, n = addr + k, n - k

    def _access(self, a, k, end, write, attempt):
        '''The piece [a, a + k) of an access that ends at ``end``: ``attempt()`` (None on a fault),
        retried after the task touches it (a ctx.alloc page, software-refilled TLB) or after the
        page is paged in by a call in the task (``panda.inject.page_in``)'''
        r = attempt()
        if r is not None:
            return r
        if self._may_touch(a, k):
            for _ in range(4):
                yield Touch(a, write)       # the task's own access: a TLB refill
                r = attempt()
                if r is not None:
                    return r
        if not self.session._inject.page_in:
            return None
        ok = yield from self._page_in(a, end - a, write, attempt)
        r = attempt()
        if r is None and ok and self.abi in _SOFT_TLB:
            # paged in (so mapped with that access): the TLB may still miss it
            for _ in range(4):
                yield Touch(a, write)
                r = attempt()
                if r is not None:
                    break
        return r

    def _note(self, a, write, how, ret):
        self.session.page_ins.append((a & ~(self.page_size - 1), write, how, ret))

    def _page_in(self, addr, n, write, attempt):
        '''The page at ``addr`` (and, with madvise, the rest of [addr, addr + n)) made present,
        writable for ``write``, by a call in the task. True: the call says the page is now
        mapped with that access.'''
        inj = self.session._inject
        mode = inj.page_in
        pg = self.page_size
        page = addr & ~(pg - 1)
        length = ((addr + n + pg - 1) & ~(pg - 1)) - page
        if mode != "fallback" and inj._populate.get(self.abi) is not False:
            adv = MADV_POPULATE_WRITE if write else MADV_POPULATE_READ
            r = yield from self._call("madvise", page, length, adv)
            if r == -EINVAL and self.abi not in inj._page_size:
                # pages bigger than 4 KiB, and a start that isn't aligned? Asked once per ABI
                pg = yield from self._probe_page_size()
                if page & (pg - 1):
                    page = addr & ~(pg - 1)
                    length = ((addr + n + pg - 1) & ~(pg - 1)) - page
                    r = yield from self._call("madvise", page, length, adv)
            if r == -EINTR:
                r = yield from self._call("madvise", page, length, adv)
            if r == -EINVAL and self.abi not in inj._populate:
                # also the answer for advice the kernel doesn't know (< 5.14): an empty range
                # tells them apart
                p = yield from self._call("madvise", page, 0, MADV_POPULATE_READ)
                inj._populate[self.abi] = p != -EINVAL
            if r == 0 or inj._populate.get(self.abi) is not False:
                self._note(page, write, "madvise", r)
                if r != 0 and length > pg:          # a page further on: this one alone
                    r = yield from self._call("madvise", page, pg, adv)
                return r == 0
        if mode == "madvise":
            return False
        if not write:
            # the kernel reads a path from the page (a missing name, or one that exists: no
            # change either way); only a fault on the page fails it, which the retry sees
            r = yield from self._call("faccessat", AT_FDCWD, page, 0)
            self._note(page, write, "faccessat", r)
            return r != -EFAULT
        # FUTEX_WAKE_OP adds 0 to the word at the page, atomically, through a write fault (the
        # contents stay as they are, whatever another thread does meanwhile); an unknown
        # comparison then ends it with -ENOSYS before any waiter is woken. So -ENOSYS is also
        # what a kernel without the call answers: the write itself tells.
        for name in ("futex_time32", "futex"):
            if name not in NUMBERS[self.abi]:
                continue
            r = yield from self._call(name, page, FUTEX_WAKE_OP | FUTEX_PRIVATE_FLAG, 0, 0, page,
                                      FUTEX_OP_ADD_ZERO)
            self._note(page, write, "futex", r)
            if r == -EFAULT:
                break               # not writable by the task
            if attempt() is not None:
                return True
            if r != -(89 if self.abi.startswith("mips") else 38):      # ENOSYS
                break
        if self._owned(addr, 1):
            # ours (ctx.alloc): random bytes where the caller's are about to go
            k = min(n, pg - (addr & (pg - 1)))
            r = yield from self._call("getrandom", addr, k, 1)        # GRND_NONBLOCK
            self._note(page, write, "getrandom", r)
            return r == k
        return False

    def _call(self, name, *args):
        return _signed((yield Syscall(name, list(args))), self.bits)

    def read(self, addr, n):
        '''``data = yield from ctx.read(addr, n)``: the task's memory. A page that isn't present
        is paged in by a call in the task (``panda.inject.page_in``); EFAULT (InjectFailed) if
        it can't be read'''
        if n <= 0:
            return b""
        out = []
        end = addr + n
        for a, k in self._pages(addr, n):
            data = yield from self._access(a, k, end, False, lambda a=a, k=k:
                                           self._direct_read(a, k))
            if data is None:
                raise InjectFailed(f"read({addr:#x}, {n})", 14)
            out.append(bytes(data))
        return b"".join(out)

    def write(self, addr, data):
        '''``yield from ctx.write(addr, data)``: with the task's own permissions: a read-only
        page, or a copy-on-write page another process shares, is never written. A page that isn't
        present (or is copy-on-write) is first faulted in writable by a call in the task
        (``panda.inject.page_in``); EFAULT (InjectFailed) where the task couldn't write'''
        data = bytes(data)
        off = 0
        end = addr + len(data)
        for a, k in self._pages(addr, len(data)):
            piece = data[off:off + k]
            ok = yield from self._access(a, k, end, True, lambda a=a, piece=piece:
                                         True if self._direct_write(a, piece) else None)
            if ok is None:
                raise InjectFailed(f"write({addr:#x}, {len(data)})", 14)
            off += k

    def alloc(self, size):
        '''``addr = yield from ctx.alloc(size)``: anonymous memory in the task, present and
        writable (MAP_POPULATE), unmapped at the session's end (or by ``ctx.free``)'''
        mips = self.abi.startswith("mips")
        # MAP_PRIVATE | MAP_ANONYMOUS | MAP_POPULATE
        anon = 0x10802 if mips else 0x8022
        name = "mmap" if self.bits == 64 or "mmap2" not in NUMBERS[self.abi] else "mmap2"
        r = yield Syscall(name, [0, size, PROT_READ | PROT_WRITE, anon,
                                 (1 << self.bits) - 1, 0])
        if -4096 < _signed(r, self.bits) < 0:
            raise InjectFailed(f"alloc({size})", -_signed(r, self.bits))
        self._allocs.append((r, size))
        return r

    def free(self, addr):
        if self._scratch and self._scratch[0] == addr:
            self._scratch = None
        for i, (a, size) in enumerate(self._allocs):
            if a == addr:
                del self._allocs[i]
                yield Syscall("munmap", [a, size])
                return

    def _scratch_area(self, n):
        '''At least n bytes of the session's scratch area (mapped on first use, grown by
        mapping a bigger one)'''
        if self._scratch and self._scratch[1] >= n:
            return self._scratch[0]
        if self._scratch:
            yield from self.free(self._scratch[0])
        size = max(16384, (n + 4095) & ~4095)
        addr = yield from self.alloc(size)
        self._scratch = (addr, size)
        return addr

    def _buffered(self, sc):
        '''``sc`` with its In/Out arguments placed in the scratch area: copy in, call, copy out'''
        bufs = [a for a in sc.args if isinstance(a, In)]
        total = sum((b.size + 15) & ~15 for b in bufs)
        base = yield from self._scratch_area(total)
        args, off = [], 0
        for a in sc.args:
            if isinstance(a, In):
                a.addr = base + off
                if a.size:
                    yield from self.write(a.addr, a.data if a.copy_in else bytes(a.size))
                off += (a.size + 15) & ~15
                args.append(a.addr)
            else:
                args.append(a)
        inner = Syscall(sc.name, args, check=sc.check, replace=sc.replace)
        try:
            v = yield inner
        finally:
            sc.retval = inner.retval
        for b in bufs:
            if b.copy_out:
                b.data = yield from self.read(b.addr, b.size)
        return v

    def read_file(self, path, limit=None, chunk=4096):
        '''``data = yield from ctx.read_file(path)``: the file's bytes (at most ``limit``) through
        openat, read and close in the task; InjectFailed if the open or a read fails'''
        fd = yield Syscall("openat", [AT_FDCWD, _path(path), O_RDONLY], check=True)
        out, total, err = [], 0, 0
        while limit is None or total < limit:
            n = chunk if limit is None else min(chunk, limit - total)
            buf = Out(n)
            r = yield Syscall("read", [fd, buf, n])
            if r <= 0:
                err = -r if r < 0 else 0
                break
            out.append(buf.data[:r])
            total += r
        yield Syscall("close", [fd])
        if err:
            raise InjectFailed(f"read({path!r})", err)
        return b"".join(out)

    def write_file(self, path, data, create=True, mode=0o644, chunk=4096):
        '''``yield from ctx.write_file(path, data)``: the file truncated and written in the task
        (created with ``mode`` if ``create``); InjectFailed if the open or a write fails'''
        data = data.encode() if isinstance(data, str) else bytes(data)
        flags = O_WRONLY | O_TRUNC
        if create:
            flags |= 0x100 if self.abi.startswith("mips") else 0o100       # O_CREAT
        fd = yield Syscall("openat", [AT_FDCWD, _path(path), flags, mode], check=True)
        off, err = 0, 0
        while off < len(data):
            w = yield Syscall("write", [fd, In(data[off:off + chunk]),
                                        len(data[off:off + chunk])])
            if w <= 0:
                err = -w if w < 0 else 5        # EIO: no progress
                break
            off += w
        yield Syscall("close", [fd])
        if err:
            raise InjectFailed(f"write({path!r})", err)
        return off


def _path(path):
    return In(path if isinstance(path, str) else bytes(path) + b"\0")


def _expand(ctx, g):
    '''Runs the generator ``g``, placing the In/Out arguments of the calls it yields'''
    send = throw = None
    while True:
        try:
            y = g.throw(throw) if throw is not None else g.send(send)
        except StopIteration as e:
            return e.value
        send = throw = None
        try:
            if isinstance(y, Syscall) and any(isinstance(a, In) for a in y.args):
                send = yield from ctx._buffered(y)
            else:
                send = yield y
        except GeneratorExit:
            g.close()
            raise
        except BaseException as e:
            throw = e


def _signed(v, bits):
    v &= (1 << bits) - 1
    return v - (1 << bits) if v >> (bits - 1) else v


class Session:
    '''A queued injection: ``done(cb)``, ``result(timeout)``, ``cancel()``'''

    def __init__(self, inject, factory):
        self._inject = inject
        self._factory = factory
        self._gen = None
        self._pending = None        # what the generator last yielded
        self._value = None          # what to send it next
        self._exc = None            # or throw
        self._event = threading.Event()
        self._callbacks = []
        self.id = None
        self.status = None
        self.value = None           # the generator's return value
        self.error = None
        self.calls = []             # the Syscall objects that went out, with their values
        self.ctx = None
        self.replaced = None        # "exited" or "execed": a replace=True call took the task
        self._over = False          # the generator returned: only the cleanup's calls remain
        self.held = False           # panda.inject.hold: at the task's own call
        self.skipped = None         # held: the value its call returned without being made
        self.page_ins = []          # (page, write, call, its value): pages ctx.read/write paged in
        self._step = None

    def done(self, cb):
        '''``cb(result, error)`` once the session is over (at once if it is)'''
        with self._inject._lock:
            if self.status is None:
                self._callbacks.append(cb)
                return self
        cb(self.value, self.error)
        return self

    def result(self, timeout=30):
        '''The generator's return value; raises its exception or the session's error. Waits,
        off the vCPU threads only.'''
        if self.status is None and not self._inject._panda.libpanda.panda_inject_can_wait():
            raise BlockingIOError("panda.inject: a callback can't wait for its session: "
                                  "use .done(cb)")
        if not self._event.wait(timeout):
            raise InjectTimeout("panda.inject", ETIMEDOUT, "no completion within the host timeout")
        if self.error is not None:
            raise self.error
        return self.value

    def cancel(self):
        return bool(self._inject._panda.libpanda.panda_inject_cancel(self.id))

    # --- the engine's next() ------------------------------------------------------------

    def _next(self, cpu, step, call):
        p = self._inject._panda
        ctx = self.ctx
        ctx.cpu = cpu
        ctx.abi = ABIS[step.abi] if 0 <= step.abi < len(ABIS) else None
        self._step = step
        if step.held and ctx.call is None:
            self.held = True
            ctx.call = HeldCall(step.call.nr, [step.call.args[i] for i in range(6)], ctx.abi)
        if self._over:
            return self._cleanup(call)
        if self._gen is None:
            g = self._factory(ctx) if callable(self._factory) else self._factory
            if not hasattr(g, "send"):
                raise TypeError("panda.inject: give a generator, or a function returning one")
            self._gen = _expand(ctx, g)
            send, throw = None, None
        elif step.calls > 0 and isinstance(self._pending, Syscall):
            sc = self._pending
            bits = ctx.bits
            v = _signed(step.ret, bits)
            v = v if -4096 < v < 0 else v & ((1 << bits) - 1)
            sc.retval = v
            send, throw = v, None
            if sc.check and v < 0:
                send, throw = None, InjectFailed(repr(sc), -v)
        else:
            send, throw = self._value, self._exc       # back after a Touch, or a refusal
        self._value = self._exc = None
        while True:
            try:
                y = self._gen.throw(throw) if throw is not None else self._gen.send(send)
            except StopIteration as e:
                self.value = e.value
                return self._cleanup(call)
            except Exception as e:      # the session's error, once ctx.alloc's are unmapped
                self.error = e
                return self._cleanup(call)
            if isinstance(y, Touch):
                self._pending = y
                step.touch = y.addr
                step.touch_write = 1 if y.write else 0
                return _AGAIN
            if not isinstance(y, Syscall):
                send, throw = None, TypeError(f"panda.inject: yield syscall(...), not {y!r}")
                continue
            name = y.name
            if isinstance(name, str) and name in _FORKS:
                send, throw = None, InjectRefused(f"{name}()", EFORK, "a fork-like call can't be "
                                                  "injected: the child would come back with "
                                                  "the injected registers")
                continue
            replace = getattr(y, "replace", False)
            if isinstance(name, str) and name in _NORETURN and not replace:
                send, throw = None, InjectRefused(f"{name}()", ENORETURN, "this call doesn't "
                                                  "return to the session (replace=True "
                                                  "replaces the task's continuation with it)")
                continue
            if isinstance(name, str) and replace and name not in _REPLACEABLE:
                st = ENORETURN if name in _NORETURN else EINVAL
                send, throw = None, InjectRefused(f"{name}()", st, "replace=True is for exit, "
                                                  "exit_group, execve and execveat")
                continue
            if isinstance(name, int):
                nr, nargs = name, -1
            else:
                e = NUMBERS[ctx.abi].get(name) if ctx.abi else None
                if e is None:
                    send, throw = None, InjectRefused(f"{name}()", None,
                                                      f"no such call for the {ctx.abi} ABI")
                    continue
                nr, nargs = e
            args = [int(a) for a in y.args]
            if len(args) > 6:
                send, throw = None, TypeError(f"{name}: at most 6 arguments")
                continue
            nargs = max(nargs, len(args)) if nargs >= 0 else -1
            call.nr = nr
            mask = (1 << 64) - 1
            for i, a in enumerate(args):
                call.args[i] = a & mask
            call.nargs = nargs
            self._pending = y
            self.calls.append(y)
            return _REPLACE if replace else _CALL

    def _cleanup(self, call):
        '''After the generator: unmap what ctx.alloc mapped, a call at a time, then finish'''
        self._over = True
        if self.ctx._allocs and self.ctx.abi:
            a, size = self.ctx._allocs.pop()
            call.nr = NUMBERS[self.ctx.abi]["munmap"][0]
            call.args[0], call.args[1], call.nargs = a, size, 2
            self._pending = None
            return _CALL
        if self.error is not None:
            return _FAIL
        ctx, step = self.ctx, self._step
        if self.held and step is not None:
            if ctx._skip is not None:
                step.verdict = _SKIP
                step.ret_value = ctx._skip
                self.skipped = ctx._skip
            else:
                step.verdict = _RESUME
                mask = 0
                for i, v in ctx._set.items():
                    step.args[i] = v
                    mask |= 1 << i
                step.set_args = mask
        return _DONE

    def _finish(self, status):
        p = self._inject._panda
        if status in (EXITED, EXECED):
            self.replaced = "exited" if status == EXITED else "execed"
            if status == EXECED and isinstance(self._pending, Syscall):
                self._pending.retval = 0
            if self._gen is not None:
                try:
                    self._gen.close()       # it never resumes: the task is gone
                except Exception as e:
                    self.error = e
            status_ok = True
        else:
            status_ok = status == OK
        if not status_ok and self.error is None:
            reason = p.ffi.string(p.libpanda.panda_inject_strerror(status)).decode()
            self.error = _CLASS.get(status, InjectRefused)("panda.inject", status, reason)
        with self._inject._lock:
            self.status = status
            cbs, self._callbacks = self._callbacks, []
        self._event.set()
        for cb in cbs:
            cb(self.value, self.error)


class Coopt:
    '''A pending ``panda.inject.coopt``: ``done(cb)``, ``result(timeout)``, ``cancel()``.
    ``session``: the session in the borrowed task (the last one tried, while it is not over);
    ``tries``: the tasks tried; ``declined``: the targets that raised Decline.'''

    def __init__(self, inject, match, gen, predicate, timeout, before_syscall=False):
        self._inject = inject
        self._gen = gen
        self._predicate = predicate
        self._timeout = timeout
        self.before_syscall = before_syscall
        self.hold_preferred = False     # coopt() sets it: the default mode
        if match is None or callable(match):
            self._names = None
            if callable(match):
                self._predicate = _both(match, predicate)
        else:
            self._names = [match] if isinstance(match, (str, int)) else list(match)
        self._numbers = {}          # ABI -> the matched call numbers
        self._event = threading.Event()
        self._callbacks = []
        self.session = None
        self.tries = 0
        self.declined = set()
        self.target = None          # dict(task=) or dict(asid=) of the task in the last session
        self.target_key = None
        self.value = None
        self.error = None
        self.over = False

    def _matches(self, cpu, callno, abi):
        if self._names is not None:
            nums = self._numbers.get(abi)
            if nums is None:
                t = NUMBERS.get(abi, {})
                nums = {n if isinstance(n, int) else t[n][0] for n in self._names
                        if isinstance(n, int) or n in t}
                self._numbers[abi] = nums
            if callno not in nums:
                return False
        return self._predicate is None or bool(self._predicate(cpu, callno))

    def done(self, cb):
        '''``cb(result, error)`` once a task has run the generator to its end (at once if one
        has)'''
        with self._inject._lock:
            if not self.over:
                self._callbacks.append(cb)
                return self
        cb(self.value, self.error)
        return self

    def result(self, timeout=60):
        '''The generator's return value; raises its exception or the session's error. Waits,
        off the vCPU threads only.'''
        if not self._event.wait(timeout):
            raise InjectTimeout("panda.inject.coopt", ETIMEDOUT, "no task ran it within the "
                                "host timeout")
        if self.error is not None:
            raise self.error
        return self.value

    def cancel(self):
        '''Stop waiting for a task; a session already running is cancelled'''
        s = self.session
        self._inject._coopt_end(self, None, InjectCancelled("panda.inject.coopt", ECANCELED,
                                                            "cancelled"))
        if isinstance(s, Session):
            s.cancel()

    def _ended(self, s, value, error):
        '''Its session in a task is over'''
        retry = isinstance(error, Decline) or (
            isinstance(error, InjectTimeout) and s._gen is None)    # the task never came back
        if isinstance(error, Decline):
            self.declined.add(self.target_key)
        if retry and not self.over:
            with self._inject._lock:
                self.session = None
            return
        self._inject._coopt_end(self, value, error)


def _both(a, b):
    return a if b is None else (lambda cpu, callno: a(cpu, callno) and b(cpu, callno))


class Inject:
    '''``panda.inject``'''

    def __init__(self, panda):
        self._panda = panda
        self._lock = threading.Lock()
        self._sessions = {}
        self._token = 0
        self._next_cb = None
        self._done_cb = None
        self._coopts = []           # pending coopt()s, oldest first
        self._entry_cb = None       # the syscalls2 entry callback (made once, kept)
        self._entry_on = False      # subscribed: while a coopt() is pending
        # ctx.read/ctx.write on a page that isn't present: "auto" (madvise(MADV_POPULATE_*),
        # else the older calls), "madvise" (only it), "fallback" (only the older calls), None
        # (no page-in: EFAULT)
        self.page_in = "auto"
        self._populate = {}         # ABI -> whether the kernel has MADV_POPULATE_* (once seen)
        self._page_size = {}        # ABI -> the kernel's page size (once a page-in asked)

    def _callbacks(self):
        ffi = self._panda.ffi
        if self._next_cb is None:
            self._next_cb = ffi.callback(
                "int(void *, CPUState *, PandaInjectStep *, PandaInjectCall *)", self._c_next)
            self._done_cb = ffi.callback("void(void *, uint64_t, int)", self._c_done)

    def _session(self, opaque):
        token = int(self._panda.ffi.cast("uintptr_t", opaque))
        with self._lock:
            return self._sessions.get(token)

    def _c_next(self, opaque, cpu, step, call):
        s = self._session(opaque)
        if s is None:
            return _FAIL
        try:
            return s._next(cpu, step, call)
        except BaseException as e:          # the generator's own exception: the session's error
            if s.error is None:
                s.error = e
            return _FAIL

    def _c_done(self, opaque, sid, status):
        token = int(self._panda.ffi.cast("uintptr_t", opaque))
        with self._lock:
            s = self._sessions.pop(token, None)
        if s is None:
            return
        try:
            s._finish(status)
        except Exception as e:      # a done callback's exception ends the run, as a callback's
            p = self._panda
            if getattr(p, "catch_exceptions", False):
                p.exit_exception = e
                p.end_analysis()
            else:
                raise

    def __call__(self, gen, asid=None, task=None, cpu=None, timeout=None):
        '''Queue a session: ``gen`` is a generator, or a function ``f(ctx)`` returning one.

        Target: ``asid`` (any thread of that address space), ``task`` (the engine task key of
        one thread: syscalls2 must be loaded) or ``cpu`` (the address space current on that
        vCPU). ``timeout``: guest seconds until it has to have finished
        (default 5; ``float("inf")``: none, though a thread not back from one of its calls
        within 30 guest seconds, ``PANDA_INJECT_ORPHAN_MS``, ends it as abandoned).
        '''
        if task is not None:
            kind, target = TARGET_TASK, task
        elif asid is not None:
            kind, target = TARGET_ASID, asid
        elif cpu is not None:
            kind, target = TARGET_ASID, self._panda.current_asid(cpu)
        else:
            raise ValueError("panda.inject: give asid=, task= or cpu=")
        return self._queue("panda.inject", gen, timeout, lambda C, tns, op, sid:
                           C.panda_inject_submit(kind, target & (2**64 - 1), tns, self._next_cb,
                                                 self._done_cb, op, sid))

    def hold(self, gen, cpu, timeout=None):
        '''From a syscalls2 entry callback (on the vCPU's thread): hold the task at the call
        being delivered and run ``gen`` there first (see the module's docstring: ``ctx.call``,
        ``ctx.set_arg``, ``ctx.skip``, ``ctx.original``). Returns the :class:`Session`.
        Raises :class:`InjectRefused` outside an entry callback (or at an AArch32 SVC or x86
        INT 0x80 entry, which can't be held), and at a held call made after its hold
        (``entry_resumed()``).'''
        return self._queue("panda.inject.hold", gen, timeout, lambda C, tns, op, sid:
                           C.panda_inject_hold(cpu, tns, self._next_cb, self._done_cb, op, sid))

    def entry_resumed(self):
        '''In a syscalls2 entry callback: whether the call is a held one, made after its hold'''
        return self._panda.libpanda.panda_inject_entry_state() == 2

    def skip(self, cpu, value, timeout=None):
        '''From a syscalls2 entry callback: the task's call is not made, and returns ``value``
        (-errno: an error). No call is injected.'''
        def g(ctx):
            ctx.skip(value)
            return
            yield
        return self.hold(g, cpu, timeout)

    def set_args(self, cpu, args, timeout=None):
        '''From a syscalls2 entry callback: the task's call is made with ``args`` (``{index:
        value}``) in place. No call is injected.'''
        def g(ctx):
            for i, v in args.items():
                ctx.set_arg(i, v)
            return
            yield
        return self.hold(g, cpu, timeout)

    def _queue(self, what, gen, timeout, start):
        p = self._panda
        ffi, C = p.ffi, p.libpanda
        p._needs_engine(what)
        p._check_guest_mutation(what)
        self._callbacks()
        s = Session(self, gen)
        s.ctx = Context(p, s)
        if timeout is None:
            tns = 0
        elif timeout == float("inf"):
            tns = 2**64 - 1
        else:
            tns = max(1, int(timeout * 1e9))
        with self._lock:
            self._token += 1
            token = self._token
            self._sessions[token] = s
        sid = ffi.new("uint64_t *")
        op = ffi.cast("void *", token)
        st = start(C, tns, op, sid)
        if st != QUEUED:
            with self._lock:
                self._sessions.pop(token, None)
            reason = ffi.string(C.panda_inject_strerror(st)).decode()
            raise _CLASS.get(st, InjectRefused)(what, st, reason)
        s.id = int(sid[0])
        return s

    def coopt(self, match, gen, predicate=None, timeout=None, before_syscall=None):
        '''Borrow the next task whose system-call entry matches and run ``gen`` in it.

        ``match``: a call name (``"read"``), a number, a list of them, or None for any call;
        a function ``f(cpu, callno)`` instead of None narrows any call. ``predicate(cpu,
        callno)`` (at the entry, the task's arguments in place: ``panda.arch.get_arg``) narrows
        a name match. Names are looked up per task ABI (``ctx.abi``'s names).

        ``before_syscall=True``: the task is held at the matched call's entry (``hold``): the
        generator runs before the call, and decides what becomes of it (``ctx.call``,
        ``ctx.set_arg``, ``ctx.skip``, ``ctx.original``). Otherwise the session targets the
        thread by its task key (``task=``), or where there is none its address space
        (``cpu=``), and runs at its next user-mode boundary: after the matched call returns,
        the task's registers back as they were; a task blocked in its call longer than
        ``timeout`` (the session's, guest seconds; default 5) is let go and the next match
        tried. The default (None) holds at the entry when ``match`` is None or a function (any
        call: the task may be about to block), and runs after the call for named calls; where
        an entry can't be held (AArch32 SVC, x86 INT 0x80) the default runs after the call there
        too, while ``before_syscall=True`` waits for an entry that can be held. The generator
        raises :class:`Decline` to give the task back: the next matching task, other than one
        that declined, gets a new generator (a function ``f(ctx)``; a generator object can't be
        restarted). Returns a :class:`Coopt`.

        Uses syscalls2's ``on_all_sys_enter`` (loaded if it isn't) while a coopt is pending:
        each system-call entry runs a Python check then; with none pending the callback is
        unsubscribed, and entries cost nothing.
        '''
        p = self._panda
        p._needs_engine("panda.inject.coopt")
        hold_preferred = before_syscall is None
        if before_syscall is None:
            before_syscall = match is None or callable(match)
        c = Coopt(self, match, gen, predicate, timeout, before_syscall)
        c.hold_preferred = hold_preferred
        if "syscalls2" not in p.plugins:
            p.load_plugin("syscalls2", {"load-info": False})
        with self._lock:
            self._coopts.append(c)
            self._subscribe()
        return c

    def _subscribe(self):
        '''(lock held) on_all_sys_enter while a coopt is pending, and only then. syscalls2
        publishes its subscriber lists whole, so a change is safe from any thread; the callback
        object is made once and kept, as a vCPU may still be about to call it.'''
        want = bool(self._coopts)
        if want == self._entry_on:
            return
        p = self._panda
        if self._entry_cb is None:
            ctype = p.ffi.typeof("on_all_sys_enter_t")
            self._entry_cb = p.ffi.callback(ctype, p._catching(self._coopt_entry,
                                                               len(ctype.args), ctype.result))
        plugin = p.plugins["syscalls2"]
        if want:
            plugin.ppp_add_cb_on_all_sys_enter(self._entry_cb)
        else:
            plugin.ppp_remove_cb_on_all_sys_enter(self._entry_cb)
        self._entry_on = want

    def _coopt_entry(self, cpu, pc, callno):
        if not self._coopts:
            return
        with self._lock:
            waiting = [c for c in self._coopts if c.session is None and not c.over]
            busy = {c.target_key for c in self._coopts if c.session is not None}
        if not waiting:
            return
        abi = self.abi(cpu)
        kind, key = self._panda.task_key(cpu)
        if kind in ("reg", "word"):
            target, tkey = dict(task=key), ("task", key)
        else:
            asid = self._panda.current_asid(cpu)
            target, tkey = dict(asid=asid), ("asid", asid)
        if tkey in busy:            # in a session of ours: its injected calls aren't matched
            return
        C = self._panda.libpanda
        state = None
        for c in waiting:
            hold = c.before_syscall
            if hold:
                if state is None:
                    state = C.panda_inject_entry_state()
                # a held call made now (2), or an entry that can't be held (0): the default
                # mode runs after the call there instead
                if state == 2 or (state == 0 and not c.hold_preferred):
                    continue
                hold = state == 1
            if tkey in c.declined or not c._matches(cpu, callno, abi):
                continue
            with self._lock:
                if c.session is not None or c.over:
                    continue
                c.session = True            # claimed
            c.tries += 1
            c.target, c.target_key = target, tkey
            try:
                if hold:
                    s = self.hold(c._gen, cpu, timeout=c._timeout)
                else:
                    s = self(c._gen, timeout=c._timeout, **target)
            except Exception as e:
                self._coopt_end(c, None, e)
                return
            with self._lock:
                c.session = s
            s.done(lambda r, e, c=c, s=s: c._ended(s, r, e))
            return

    def _coopt_end(self, c, value, error):
        with self._lock:
            if c.over:
                return
            c.over = True
            c.value, c.error = value, error
            if c in self._coopts:
                self._coopts.remove(c)
            self._subscribe()
            cbs, c._callbacks = c._callbacks, []
        c._event.set()
        for cb in cbs:
            cb(value, error)

    def abi(self, cpu):
        '''The ABI name an injection into the task on ``cpu`` would use now, or None'''
        a = self._panda.libpanda.panda_inject_abi(cpu)
        return ABIS[a] if 0 <= a < len(ABIS) else None

    def stats(self):
        st = self._panda.ffi.new("PandaInjectStats *")
        self._panda.libpanda.panda_inject_stats(st)
        return {k: getattr(st, k) for k in ("submitted", "calls", "restarts", "completed",
                                             "abandoned", "stale", "overframes", "leaked", "held",
                                             "queued", "replaced", "holds", "skipped",
                                             "resumed")}
