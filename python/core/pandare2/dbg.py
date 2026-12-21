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

From any vCPU callback, dbg.stop(cpu, reason) stops the VM: in an address hook (panda.hook,
dbg.breakpoint) before the hooked instruction, elsewhere at the end of the current block.
wait(), step() and cont() block, so they run on a thread of their own (queue_blocking, or the
REPL that dbg.repl() starts at a stop), never in a callback.
'''
import threading
from collections import namedtuple

Stop = namedtuple("Stop", "cpu pc reason")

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
        self.stop_info = None       # the current Stop, None while running
        self._skip = None           # the vCPU whose stop site the engine skips until cleared
        self._cb = self._ffi.callback("void(void *, bool, int)", self._on_state)
        self._lib.panda_debug_on_stop(self._cb, self._ffi.NULL)

    # ---- stopping (any thread; from vCPU callbacks too)
    def stop(self, cpu, reason="stop"):
        '''Stop the VM for the debugger, from a vCPU callback of cpu's.'''
        with self._lock:
            self._why[cpu.cpu_index] = reason
        if self._lib.panda_debug_stop(cpu):
            self._skip = cpu

    def interrupt(self):
        '''Stop the VM from outside the vCPUs (like gdb's ^C).'''
        self._why[-1] = "interrupt"
        self._lib.panda_stop(RUN_STATE_DEBUG)

    def breakpoint(self, addr, cond=None, **hook_kwargs):
        '''A breakpoint at addr (panda.hook's filters: kernel, asid, procname, pid, ...).'''
        return Breakpoint(self, addr, cond, hook_kwargs)

    def _on_state(self, opaque, running, state):
        # main loop thread, BQL held: QEMU's VM change-state handler
        if running:
            self._stopped.clear()
            return
        if not self._lib.panda_debug_stopped():
            return
        with self._lock:
            cpu, reason = None, "external"
            if self._stepping is not None:
                cpu, reason = self._stepping, "step"
            for idx in sorted(k for k in self._why if k >= 0):
                cpu, reason = self._lib.panda_cpu_by_index(idx), self._why.pop(idx)
                break
            if cpu is None:
                self._why.pop(-1, None)
                cpu = self._panda.get_cpu()
            self.stop_info = Stop(cpu, self._panda.arch.get_pc(cpu), reason)
        self._stopped.set()

    # ---- waiting and resuming (a thread of its own)
    def wait(self, timeout=None):
        '''Block until the VM is in a debug stop; the Stop, or None on timeout.'''
        if not self._stopped.wait(timeout):
            return None
        return self.stop_info

    def _resume(self):
        self.stop_info = None
        self._stopped.clear()
        self._panda.queue_main_loop_wait_fn(self._lib.panda_cont)

    def step(self, n=1, timeout=10):
        '''Run n instructions of the stopped vCPU (interrupts and timers held); the last Stop.'''
        s = self.stop_info
        for _ in range(n):
            cpu = s.cpu
            self._lib.panda_debug_single_step(cpu, 1)
            self._stepping = cpu
            self._resume()
            s = self.wait(timeout)
            self._stepping = None
            self._lib.panda_debug_single_step(cpu, 0)
            if self._skip is not None:          # the stop site's hooks ran before the stop
                self._lib.panda_debug_skip_clear(self._skip)
                self._skip = None
            if s is None:
                raise TimeoutError("step: no stop")
            if s.reason != "step":
                break                           # a breakpoint or stop() inside the step
        return s

    def cont(self):
        '''Resume the guest (stepping over the stop site first, as gdb does).'''
        if self._skip is not None:
            s = self.step()
            if s.reason != "step":
                return                          # stopped again inside the step
        self._resume()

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
        '''n instructions at addr (default pc): capstone if installed, else QEMU's disassembler.'''
        cpu = cpu or self.cpu
        addr = self.pc(cpu) if addr is None else addr
        try:
            import capstone
            md = _capstone(self._panda.arch_name, capstone)
            code = self.read(addr, 16 * n, cpu)
            return [f"{i.address:#x}: {i.mnemonic} {i.op_str}" for i in md.disasm(code, addr, n)]
        except ImportError:
            return _objdump(self._panda.arch_name, self.read(addr, 16 * n, cpu), addr, n)

    def repl(self, banner=None):
        '''An interactive Python prompt at the stop: dbg, panda, cpu, stop in scope.'''
        import code
        scope = dict(dbg=self, panda=self._panda, cpu=self.cpu, stop=self.stop_info)
        try:
            from IPython import embed
            embed(user_ns=scope, banner1=banner or "")
        except ImportError:
            code.interact(banner=banner, local=scope)


def _objdump(arch, code, addr, n):
    '''Without capstone: the host's objdump on the bytes (binutils knows x86_64 and aarch64).'''
    import subprocess
    import tempfile
    m = {"x86_64": "i386:x86-64", "i386": "i386", "aarch64": "aarch64", "arm": "arm"}[arch]
    with tempfile.NamedTemporaryFile(suffix=".bin") as f:
        f.write(code)
        f.flush()
        out = subprocess.run(["objdump", "-D", "-b", "binary", "-m", m, f"--adjust-vma={addr:#x}",
                              f.name], capture_output=True, text=True).stdout
    lines = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[0].strip().endswith(":"):
            lines.append(f"{int(parts[0].strip()[:-1], 16):#x}: {' '.join(parts[2:]).strip()}")
    return lines[:n]


def _capstone(arch, cs):
    table = {"x86_64": (cs.CS_ARCH_X86, cs.CS_MODE_64), "i386": (cs.CS_ARCH_X86, cs.CS_MODE_32),
             "aarch64": (cs.CS_ARCH_ARM64, cs.CS_MODE_ARM), "arm": (cs.CS_ARCH_ARM, cs.CS_MODE_ARM)}
    return cs.Cs(*table[arch])
