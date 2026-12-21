'''
panda.dbg: stop, inspect, step and continue the guest from Python, in-process.

A stop is QEMU's debug stop (the VM in RUN_STATE_DEBUG, every vCPU paused, the virtual clock
held), the same stop a gdbstub breakpoint makes, so a gdb attached with -gdb sees it too. Reads
go straight to the engine (no protocol): registers and guest memory cost about a microsecond.

    dbg = panda.dbg
    bp = dbg.breakpoint(addr, cond=lambda cpu: panda.arch.get_reg(cpu, "RDI") == 3)

    @panda.queue_blocking
    def session():
        stop = dbg.wait()               # Stop(cpu, pc, reason)
        print(dbg.regs(), dbg.read(stop.pc, 16), dbg.disas())
        dbg.step(3)
        bp.delete()
        dbg.cont()

From any vCPU callback, dbg.stop(cpu, reason) stops the VM. Where that vCPU stops:
- an address hook (panda.hook, dbg.breakpoint): before the hooked instruction; the site's
  callbacks have run once and do not run again when the vCPU resumes over it;
- a system call's entry (syscalls2 enter callbacks): at the kernel's entry point, the system
  call instruction done (x86_64: the syscall entry; aarch64: the exception vector);
- any other callback (system call returns, memory callbacks, ...): when the vCPU leaves the
  block it is executing, before it runs another.
The other vCPUs stop where they are when the VM stops. Stop.cpu is the vCPU that asked; other
vCPUs that asked for the same stop are in Stop.others. step() runs only the given vCPU, the
others stay stopped; cont() first steps every vCPU stopped at a hook site over it, as gdb steps
over a breakpoint. interrupt() stops the VM from another thread (Stop.reason "interrupt").

Under KVM there are no address hooks: breakpoint() raises NotImplementedError; interrupt(),
the reads, step() and cont() work (the registers are synchronized from KVM at each stop).

wait(), step() and cont() block, so they run on a thread of their own (queue_blocking, or the
REPL that dbg.repl() starts at a stop), never in a callback.
'''
import threading
from collections import namedtuple

# cpu: the vCPU reported; reason: the Breakpoint, stop()'s reason, "step", "interrupt" or
# "external" (gdb, the monitor); others: (cpu, reason) of other vCPUs that asked for the same stop
Stop = namedtuple("Stop", "cpu pc reason others", defaults=((),))

RUN_STATE_DEBUG = 0     # QAPI RunState "debug"


class Breakpoint:
    '''A debugger breakpoint: an address hook that stops when cond(cpu) is true (or always).'''

    def __init__(self, dbg, addr, cond, hook_kwargs):
        self.addr, self.cond, self.hits = addr, cond, 0

        def fire(cpu, tb, h):
            if self.cond is None or self.cond(cpu):
                self.hits += 1
                dbg.stop(cpu, self)
        self._hook = dbg._panda.hook(addr, **hook_kwargs)(fire)

    def enable(self):
        self._hook.enable()

    def disable(self):
        self._hook.disable()

    def delete(self):
        self._hook.delete()

    def __repr__(self):
        return f"Breakpoint({self.addr:#x}, hits={self.hits})"


class Debugger:
    def __init__(self, panda):
        self._panda = panda
        self._lib = panda.libpanda
        self._ffi = panda.ffi
        self._stopped = threading.Event()
        self._lock = threading.Lock()
        self._why = {}              # cpu_index -> reason, set by stop() before the VM stops
        self._stepping = None       # the vCPU being single-stepped
        self._step_error = False
        self.stop_info = None       # the current Stop, None while running
        self._bps = []              # shorthand breakpoints (b/d), numbered from 1
        self._skip = {}             # cpu_index -> vCPU stopped at a hook site (skipped once on resume)
        self._cb = self._ffi.callback("void(void *, bool, int)", self._on_state)
        self._lib.panda_debug_on_stop(self._cb, self._ffi.NULL)

    # ---- stopping (any thread; from vCPU callbacks too)
    def stop(self, cpu, reason="stop"):
        '''Stop the VM for the debugger, from a vCPU callback of cpu's.'''
        with self._lock:
            self._why[cpu.cpu_index] = reason
            if self._lib.panda_debug_stop(cpu):
                self._skip[cpu.cpu_index] = cpu

    def interrupt(self):
        '''Stop the VM from outside the vCPUs (like gdb's ^C): any thread but a vCPU's.'''
        with self._lock:
            self._why[-1] = "interrupt"
        self._lib.panda_stop(RUN_STATE_DEBUG)

    def breakpoint(self, addr, cond=None, **hook_kwargs):
        '''A breakpoint at addr (panda.hook's filters: kernel, asid, procname, pid, ...).'''
        return Breakpoint(self, addr, cond, hook_kwargs)

    def _on_state(self, opaque, running, state):
        # main loop thread, BQL held: QEMU's VM change-state handler, every vCPU paused
        if running:
            self._stopped.clear()
            return
        if not self._lib.panda_debug_stopped():
            return
        with self._lock:
            hits = [(self._lib.panda_cpu_by_index(i), r) for i, r in sorted(self._why.items())
                    if i >= 0]
            outside = self._why.pop(-1, None)
            self._why.clear()
            mine = [h for h in hits if self._stepping is not None and
                    h[0].cpu_index == self._stepping.cpu_index]
            if mine:                            # a breakpoint or stop() inside the step
                cpu, reason = mine[0]
                hits.remove(mine[0])
            elif self._stepping is not None:
                cpu, reason = self._stepping, "step"
            elif hits:
                cpu, reason = hits.pop(0)
            else:
                cpu, reason = self._panda.get_cpu(), outside or "external"
            self.stop_info = Stop(cpu, self._panda.arch.get_pc(cpu), reason, tuple(hits))
        self._stopped.set()

    # ---- waiting and resuming (a thread of its own)
    def wait(self, timeout=None):
        '''Block until the VM is in a debug stop; the Stop, or None on timeout.'''
        if not self._stopped.wait(timeout):
            return None
        return self.stop_info

    def _resume(self, fn, *args):
        self.stop_info = None
        self._stopped.clear()
        self._panda.queue_main_loop_wait_fn(fn, list(args))

    def _step_cpu(self, cpu):
        # main loop thread
        if self._lib.panda_debug_step_cpu(cpu) < 0:
            self._step_error = True
            self._stopped.set()

    def step(self, n=1, cpu=None, timeout=10):
        '''Run n instructions of the stopped vCPU (or of cpu), interrupts and timers held where
        the accelerator can; every other vCPU stays stopped. The last Stop: reason "step", or
        the breakpoint or stop() met on the way.'''
        s = self.stop_info
        if s is None:
            raise RuntimeError("step: the VM is not in a debug stop")
        cpu = cpu or s.cpu
        for _ in range(n):
            self._stepping = cpu
            self._step_error = False
            before = self.stop_info
            self._resume(self._step_cpu, cpu)
            s = self.wait(timeout)
            self._stepping = None
            self._lib.panda_debug_single_step(cpu, 0)
            if self._step_error:
                self.stop_info = before
                raise RuntimeError(f"step: {self._panda.accel.upper()} cannot single-step "
                                   "this vCPU")
            if self._skip.pop(cpu.cpu_index, None) is not None:
                self._lib.panda_debug_skip_clear(cpu)   # its stop site's hooks ran before the stop
            if s is None:
                raise TimeoutError("step: no stop")
            if s.reason != "step":
                break
        return s

    def cont(self):
        '''Resume the guest: each vCPU stopped at a hook site first steps over it (as gdb steps
        over a breakpoint), then every vCPU runs. None, or the Stop met while stepping over.'''
        if self.stop_info is None:
            raise RuntimeError("cont: the VM is not in a debug stop")
        for cpu in list(self._skip.values()):
            s = self.step(cpu=cpu)
            if s.reason != "step":
                return s
        self._resume(self._lib.panda_cont)
        return None

    # ---- inspecting (while stopped; also fine from a callback)
    @property
    def cpu(self):
        return self.stop_info.cpu if self.stop_info else self._panda.get_cpu()

    def reg(self, name, cpu=None):
        return self._panda.arch.get_reg(cpu or self.cpu, name)

    def regs(self, cpu=None):
        cpu = cpu or self.cpu
        return {n: self._panda.arch.get_reg(cpu, n) for n in self._panda.arch.registers}

    def pc(self, cpu=None):
        return self._panda.arch.get_pc(cpu or self.cpu)

    def read(self, addr, n, cpu=None):
        return bytes(self._panda.virtual_memory_read(cpu or self.cpu, addr, n))

    def write(self, addr, data, cpu=None):
        self._panda.virtual_memory_write(cpu or self.cpu, addr, data)

    def proc(self, cpu=None):
        '''The current process name (osi), or None.'''
        try:
            return self._panda.get_process_name(cpu or self.cpu)
        except Exception:
            return None

    def disas(self, addr=None, n=5, cpu=None):
        '''n instructions at addr (default pc), as text, disassembled with capstone.'''
        try:
            import capstone
        except ImportError:
            raise RuntimeError("panda.dbg.disas needs the capstone package") from None
        cpu = cpu or self.cpu
        addr = self.pc(cpu) if addr is None else addr
        md = _capstone(self._panda.arch_name, capstone)
        code = self.read(addr, 16 * n, cpu)
        return [f"{i.address:#x}: {i.mnemonic} {i.op_str}".rstrip()
                for i in md.disasm(code, addr, n)]

    # ---- gdb-style shorthand (dbg.repl(), dbg.cmd())
    def cmd(self, line, scope=None, timeout=None):
        '''Run one gdb-style command on this debugger; its output as text, or None when the line
        is not one (it is Python then). See _SHORTHAND for the commands. Expressions are Python
        evaluated in scope, with $<register> ($pc, $sp, $rax, $x0, ...) as the register's value.'''
        words = line.strip().split(None, 1)
        if not words:
            return None
        verb, arg = words[0], (words[1] if len(words) > 1 else "")
        if verb.startswith("x/") or verb == "x":
            return self._cmd_x(verb[2:], arg, scope)
        fn = _SHORTHAND.get(verb)
        if fn is None or (not arg and verb in _NEEDS_ARG):
            return None
        return fn(self, arg, scope or {}, timeout)

    def _eval(self, expr, scope):
        import re
        expr = re.sub(r"\$(\w+)", lambda m: str(self._reg_value(m.group(1))), expr)
        return eval(expr, dict(scope or {}))

    def _reg_value(self, name):
        arch = self._panda.arch
        n = name.upper()
        if n == "SP" and n not in arch.registers and arch.reg_sp is not None:
            return arch.get_reg(self.cpu, arch.reg_sp)
        return arch.get_reg(self.cpu, n)

    def _describe(self, s):
        if s is None:
            return "no stop"
        line = f"vCPU {s.cpu.cpu_index} stopped at {s.pc:#x}: {s.reason}"
        try:
            line += "\n  " + self.disas(s.pc, 1, s.cpu)[0]
        except Exception:
            pass
        return line

    def _cmd_break(self, arg, scope, timeout):
        bp = self.breakpoint(int(self._eval(arg, scope)))
        self._bps.append(bp)
        return f"breakpoint {len(self._bps)} at {bp.addr:#x}"

    def _cmd_delete(self, arg, scope, timeout):
        ids = [int(a) for a in arg.split()] or list(range(1, len(self._bps) + 1))
        for i in ids:
            if 0 < i <= len(self._bps) and self._bps[i - 1] is not None:
                self._bps[i - 1].delete()
                self._bps[i - 1] = None
        return None if arg else "all breakpoints deleted"

    def _cmd_info(self, arg, scope, timeout):
        what = arg.split()
        if what and what[0] in ("r", "reg", "registers"):
            regs = self.regs() if len(what) == 1 else {r.upper(): self._reg_value(r)
                                                         for r in what[1:]}
            return "\n".join(f"{n:<8} {v:#x}" for n, v in regs.items())
        if what and what[0] in ("b", "break", "breakpoints"):
            return "\n".join(f"{i}  {bp.addr:#x}  hits {bp.hits}"
                             for i, bp in enumerate(self._bps, 1) if bp is not None) \
                or "no breakpoints"
        return "info r [reg...] | info b"

    def _cmd_cont(self, arg, scope, timeout):
        s = self.cont()
        if s is None:
            try:
                s = self.wait(timeout)
            except KeyboardInterrupt:           # ^C at the prompt: as gdb, stop the guest
                self.interrupt()
                s = self.wait(10)
        return self._describe(s) if s else "running (dbg.wait() for the next stop)"

    def _cmd_stepi(self, arg, scope, timeout):
        return self._describe(self.step(int(self._eval(arg, scope)) if arg else 1))

    def _cmd_print(self, arg, scope, timeout):
        v = self._eval(arg, scope)
        return f"{v:#x} ({v})" if isinstance(v, int) else repr(v)

    def _cmd_disas(self, arg, scope, timeout):
        a = arg.split()
        addr = int(self._eval(a[0], scope)) if a else None
        return "\n".join(self.disas(addr, int(a[1]) if len(a) > 1 else 8))

    def _cmd_bt(self, arg, scope, timeout):
        return "bt: not yet (no backtraces in panda.dbg yet)"

    def _cmd_x(self, spec, arg, scope):
        import re
        m = re.fullmatch(r"(\d*)([xduoticsabhwg]*)", spec)
        if m is None or not arg:
            return None
        n = int(m.group(1) or 1)
        fmts = [c for c in m.group(2) if c not in "bhwg"]
        sizes = [c for c in m.group(2) if c in "bhwg"]
        if len(fmts) > 1 or len(sizes) > 1:
            return None
        fmt = fmts[0] if fmts else "x"
        addr = int(self._eval(arg, scope))
        if fmt == "i":
            return "\n".join(self.disas(addr, n))
        if fmt == "s":
            text = self.read(addr, 256).split(b"\0", 1)[0]
            return f"{addr:#x}: {text!r}"
        size = {"b": 1, "h": 2, "w": 4, "g": 8}[sizes[0] if sizes else ("b" if fmt == "c" else "w")]
        data = self.read(addr, n * size)
        order = "big" if self._panda.arch_name in _BIG_ENDIAN else "little"
        vals = [int.from_bytes(data[i:i + size], order, signed=fmt == "d")
                for i in range(0, n * size, size)]
        show = {"x": lambda v: f"{v:#0{2 * size + 2}x}", "d": str, "u": str, "o": oct,
                "t": lambda v: f"{v:0{8 * size}b}", "a": hex, "c": lambda v: repr(chr(v))}[fmt]
        per = max(1, 16 // size) if fmt != "c" else 8
        return "\n".join(f"{addr + i * size:#x}: " + " ".join(show(v) for v in vals[i:i + per])
                         for i in range(0, n, per))

    def repl(self, banner=None):
        '''An interactive prompt at the stop: Python with dbg, panda, cpu and stop in scope, and
        gdb-style shorthand (dbg.cmd): b ADDR, d N, delete, info b, c, si [N], x/NFU ADDR, x/Ni $pc,
        info r [REG...], p EXPR, disas [ADDR [N]], bt. A line that is one of these runs as the
        command; any other line is Python (write (c) or print(c) for a Python name c).'''
        import code
        scope = dict(dbg=self, panda=self._panda, cpu=self.cpu, stop=self.stop_info)
        dbg = self

        if self.stop_info is not None and banner is None:
            banner = self._describe(self.stop_info)
        try:
            from IPython import embed

            def shorthand(lines):
                if len(lines) == 1 and dbg._is_cmd(lines[0]):
                    return [f"print(dbg.cmd({lines[0].strip()!r}, globals()) or '')\n"]
                return lines
            scope["_dbg_shorthand"] = shorthand
            embed(user_ns=scope, banner1=banner or "",
                  exec_lines=["get_ipython().input_transformers_cleanup.append(_dbg_shorthand)"])
        except ImportError:
            class Console(code.InteractiveConsole):
                def push(self, line, *a, **kw):
                    if not self.buffer and dbg._is_cmd(line):
                        try:
                            out = dbg.cmd(line, self.locals)
                        except Exception as e:
                            out = f"{type(e).__name__}: {e}"
                        if out:
                            print(out)
                        return False
                    return super().push(line, *a, **kw)
            Console(scope).interact(banner=banner or "")

    def _is_cmd(self, line):
        import re
        words = line.strip().split(None, 1)
        if not words:
            return False
        v = words[0]
        if v.startswith("x/"):
            return re.fullmatch(r"x/\d*[xduoticsabhwg]{0,2}", v) is not None and len(words) > 1
        return v in _SHORTHAND and (len(words) > 1 or v not in _NEEDS_ARG) and \
            not re.match(r"\s*\w+\s*(=|\(|\.|\[)", line)



def _capstone(arch, cs):
    '''A capstone disassembler for a PANDA arch name.'''
    if arch not in _CS:
        raise NotImplementedError(f"panda.dbg.disas: no capstone mode for {arch}")
    a, mode = _CS[arch]
    md = cs.Cs(getattr(cs, a), _mode(cs, mode))
    return md


def _mode(cs, names):
    m = 0
    for n in names:
        m |= getattr(cs, n)
    return m


# arch -> (capstone arch, capstone mode flags); loongarch64 needs capstone 6
_CS = {
    "x86_64": ("CS_ARCH_X86", ["CS_MODE_64"]),
    "i386": ("CS_ARCH_X86", ["CS_MODE_32"]),
    "aarch64": ("CS_ARCH_ARM64", ["CS_MODE_ARM"]),
    "arm": ("CS_ARCH_ARM", ["CS_MODE_ARM"]),
    "mips": ("CS_ARCH_MIPS", ["CS_MODE_MIPS32", "CS_MODE_BIG_ENDIAN"]),
    "mipsel": ("CS_ARCH_MIPS", ["CS_MODE_MIPS32", "CS_MODE_LITTLE_ENDIAN"]),
    "mips64": ("CS_ARCH_MIPS", ["CS_MODE_MIPS64", "CS_MODE_BIG_ENDIAN"]),
    "mips64el": ("CS_ARCH_MIPS", ["CS_MODE_MIPS64", "CS_MODE_LITTLE_ENDIAN"]),
    "ppc": ("CS_ARCH_PPC", ["CS_MODE_32", "CS_MODE_BIG_ENDIAN"]),
    "ppc64": ("CS_ARCH_PPC", ["CS_MODE_64", "CS_MODE_BIG_ENDIAN"]),
    "riscv32": ("CS_ARCH_RISCV", ["CS_MODE_RISCV32", "CS_MODE_RISCVC"]),
    "riscv64": ("CS_ARCH_RISCV", ["CS_MODE_RISCV64", "CS_MODE_RISCVC"]),
    "loongarch64": ("CS_ARCH_LOONGARCH", ["CS_MODE_LOONGARCH64"]),
}


_SHORTHAND = {
    "b": Debugger._cmd_break, "break": Debugger._cmd_break,
    "d": Debugger._cmd_delete, "delete": Debugger._cmd_delete,
    "info": Debugger._cmd_info, "i": Debugger._cmd_info,
    "c": Debugger._cmd_cont, "continue": Debugger._cmd_cont,
    "si": Debugger._cmd_stepi, "stepi": Debugger._cmd_stepi,
    "p": Debugger._cmd_print, "print": Debugger._cmd_print,
    "disas": Debugger._cmd_disas, "bt": Debugger._cmd_bt,
}
_NEEDS_ARG = {"b", "break", "d", "p", "print", "info", "i"}
_BIG_ENDIAN = {"mips", "mips64", "ppc", "ppc64"}
