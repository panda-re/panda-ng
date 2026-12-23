'''
panda.dbg: stop, inspect, step and continue the guest from Python, in-process.

A stop is QEMU's debug stop (the VM in RUN_STATE_DEBUG, every vCPU paused, the virtual clock
held), the same stop a gdbstub breakpoint makes, so a gdb attached with -gdb sees it too. Reads
go straight to the engine (no protocol): registers and guest memory cost about a microsecond.

    dbg = panda.dbg
    bp = dbg.breakpoint(addr, cond=lambda cpu: panda.arch.get_reg(cpu, "RDI") == 3)

    @panda.queue_blocking
    def session():
        stop = dbg.wait()               # Stop(cpu, pc, reason, others)
        dbg.context()                   # registers, code and stack at the stop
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
over a breakpoint. next() and finish() step over and out: every vCPU runs while a called function
does, and they follow the guest thread when the kernel moves it to another vCPU. A step of any kind
that arrives at a breakpoint is a hit of it. interrupt() stops the VM from another thread
(Stop.reason "interrupt"; Stop.cpu is a vCPU that was not idle, if there is one).

Under KVM there are no address hooks: breakpoint(), next() and finish() raise NotImplementedError;
interrupt(), the reads, step() and cont() work (the registers are synchronized from KVM at each
stop).

wait(), step(), next(), finish() and cont() block, so they run on a thread of their own
(queue_blocking, a listener, or the REPL that dbg.repl() starts at a stop), never in a callback.

A frontend follows the VM with dbg.listen(stopped=..., continued=...): any number of listeners,
called in order on a thread of their own. dbg.serve_dap() is one: a server for editors that speak
the Debug Adapter Protocol (pandare2.dap).
'''
import contextlib
import itertools
import threading
from collections import namedtuple
from enum import Enum

RUN_STATE_DEBUG = 0     # QAPI RunState "debug"


class StopKind(Enum):
    '''Why the VM stopped (Stop.kind).'''
    BREAKPOINT = "breakpoint"   # a dbg.breakpoint()
    CALLBACK = "callback"       # dbg.stop() from a callback
    STEP = "step"               # the end of dbg.step(), next() or finish(), at no breakpoint
    INTERRUPT = "interrupt"     # dbg.interrupt()
    EXTERNAL = "external"       # an attached gdb, the monitor


class Stop(namedtuple("Stop", "cpu pc reason others", defaults=((),))):
    '''
    A debug stop.

    - `cpu`, `pc`: the vCPU reported, and where it stopped;
    - `reason`: the Breakpoint, stop()'s reason, "step", "interrupt" or "external";
    - `others`: (cpu, reason) of the other vCPUs that asked for the same stop;
    - `kind`: the StopKind of `reason`;
    - `breakpoints`: every Breakpoint that hit, on any vCPU, the reported vCPU's first; `hit_ids`
      are their ids;
    - `callbacks`: the reasons given to stop() by every callback that asked for the stop;
    - `threads`: the threading.Threads whose step or interrupt() made the stop.
    '''
    kind = StopKind.EXTERNAL
    breakpoints = ()
    callbacks = ()
    threads = frozenset()

    @property
    def hit_ids(self):
        return tuple(b.id for b in self.breakpoints)


# One register: size in bytes
Register = namedtuple("Register", "name value size")
# What next() and finish() need to know of an instruction: kind is "call", "trap" (a system call or
# breakpoint instruction), "return", "eret" (from an exception), "jump", "unsure" (a jump that may
# be a return), "halt", "other", or "unreadable"; near: a call to code beside it
Flow = namedtuple("Flow", "kind size near text", defaults=(False, ""))
# What a vCPU left unfinished at an address: _thread(), the ids of the breakpoints there that have let
# it pass since, and an x86 rep's count
_Left = namedtuple("_Left", "thread seen rounds")
# One disassembled instruction: raw its bytes; text "(bad)" where there is no instruction
Insn = namedtuple("Insn", "addr raw text")


class Breakpoint:
    '''A debugger breakpoint: an address hook that stops when cond(cpu) is true (or always). `id`
    is its number, never used again in this debugger; `thread` is the threading.Thread that made it.

    A vCPU that arrives here by a step hits it as one that runs here does: `hits` counts it and cond is
    tested once, and the vCPU leaves without a second hit, also when the instruction is interrupted
    before it completes (a page fault, a round of an x86 rep) and starts again.'''

    name = None                 # what breakpoint() was given, if not an address
    pid = None                  # by name in a program: its process

    def __init__(self, dbg, addr, cond, hook_kwargs):
        self.addr, self.cond, self.hits, self.enabled = addr, cond, 0, True
        self.id = next(dbg._bp_ids)
        self.thread = threading.current_thread()
        self._dbg = dbg

        def fire(cpu, tb, h):
            if dbg._unfinished and dbg._again(cpu, tb, self):
                return
            if self.pid is not None and self.pid != dbg._pid(cpu):
                return      # the process has ended, and another one has its page table's address now
            if self.cond is None or self.cond(cpu):
                self.hits += 1
                dbg.stop(cpu, self)
        self._hook = dbg._panda.hook(addr, **hook_kwargs)(fire)
        dbg._bps[self.id] = self

    def enable(self):
        self._hook.enable()
        self.enabled = True

    def disable(self):
        self._hook.disable()
        self.enabled = False

    def delete(self):
        self._hook.delete()
        self.enabled = False
        self._dbg._bps.pop(self.id, None)

    def __repr__(self):
        return f"Breakpoint({self.id}, {self.addr:#x}, hits={self.hits})"


class Listener:
    '''What dbg.listen() returns; remove() ends it.'''

    def __init__(self, dbg, stopped, continued, ended):
        self._dbg, self.stopped, self.continued, self.ended = dbg, stopped, continued, ended

    def remove(self):
        self._dbg._unlisten(self)


class Debugger:
    def __init__(self, panda):
        self._panda = panda
        self._lib = panda.libpanda
        self._ffi = panda.ffi
        self._stopped = threading.Event()
        self._focus = {}            # thread ident -> its vCPU, in focus()
        self.ended = False          # panda.run() has returned: there is no machine to debug
        self._lock = threading.Lock()
        self._why = {}              # cpu_index -> [reason], set by stop() before the VM stops
        self._stepping = None       # the vCPU being single-stepped
        self._step_error = False
        self.stop_info = None       # the current Stop, None while running
        self._bps = {}              # id -> Breakpoint, those not deleted
        self._bp_ids = itertools.count(1)
        self._listeners = []
        self._events = None         # the listeners' queue, while there are any
        self._by = None             # the thread that is, or was last, in step() or cont()
        self._inside = False        # in step() or cont(): their own stops are not events
        self._unfinished = {}       # address -> {cpu_index: _Left}: see _again()
        self._resuming = False      # cont() has queued the VM's start
        self._last_regs = None      # cpu_index -> registers at the last stop, for context()
        self.context_sections = ("regs", "code", "stack")   # what context() shows by default
        self.context_on_stop = True                         # repl() shows it at each stop
        self._flows = {}            # disassemblers, for next() and finish()
        self._symbols = None        # dbg.symbols, once used
        self._stack_word = None     # x86_64: (the system call entry, _find_stack_word() of it)
        self._skip = {}             # cpu_index -> vCPU stopped at a hook site (skipped once on resume)
        self._cb = self._ffi.callback("void(void *, bool, int)", self._on_state)
        self._lib.panda_debug_on_stop(self._cb, self._ffi.NULL)

    # ---- stopping (any thread; from vCPU callbacks too)
    def stop(self, cpu, reason="stop"):
        '''Stop the VM for the debugger, from a vCPU callback of cpu's.'''
        with self._lock:
            self._why.setdefault(cpu.cpu_index, []).append(reason)
        # Without the lock: the first call can take the BQL, which _on_state holds. The VM can't
        # stop before this vCPU leaves its callback.
        if self._lib.panda_debug_stop(cpu):
            self._skip[cpu.cpu_index] = cpu

    def interrupt(self):
        '''Stop the VM from outside the vCPUs (like gdb's ^C): any thread but a vCPU's. It ends a
        step() or cont() that another thread is in; at a stop it does nothing, and returns False.'''
        with self._lock:
            if self.stop_info is not None and not self._inside:
                return False
            self._why.setdefault(-1, []).append(threading.current_thread())
        self._panda.queue_main_loop_wait_fn(self._stop_now)
        return True

    def _stop_now(self):
        # main loop thread: interrupt()'s. Between two steps the VM is stopped already: what
        # resumes it next sees the request (_held)
        if -1 in self._why:
            self._lib.panda_stop(RUN_STATE_DEBUG)
            with self._lock:
                if not self._inside and not self._resuming:
                    self._why.pop(-1, None)

    def _held(self):
        '''Main loop thread, about to resume: whether an interrupt() came first. It is a stop then.'''
        if -1 not in self._why:
            return False
        self._on_state(self._ffi.NULL, False, RUN_STATE_DEBUG)
        return True

    def breakpoint(self, addr, cond=None, **hook_kwargs):
        '''
        A breakpoint at addr (panda.hook's filters: kernel, asid, procname, pid, ...), or by name as
        dbg.symbols.find() takes it: "vfs_read", "libc.so.6!read", "file.c:12". A name is looked up now,
        in the kernel and the current process, and one in a program is a breakpoint in that process
        only (its address space), unless a filter says otherwise. It is at the function's first
        instruction, where the arguments are in their registers.
        '''
        name = pid = None
        if isinstance(addr, str):
            from .dbgstack import place
            found = place(self, addr)
            addr, name = found.addr, f"{found.module}!{found.name}"
            if not {"asid", "procname", "pid", "proc_filter"} & set(hook_kwargs) and not found.kernel:
                hook_kwargs["asid"], pid = self._panda.current_asid(self.cpu), self._pid(self.cpu)
            hook_kwargs.setdefault("kernel", found.kernel)
        bp = Breakpoint(self, addr, cond, hook_kwargs)
        bp.name, bp.pid = name, pid
        return bp

    def _pid(self, cpu):
        proc = self._panda.get_current_process(cpu)
        return proc.pid if proc else None

    # ---- symbols and backtraces (nothing is loaded before the first question)
    @property
    def symbols(self):
        '''Names, files and lines of addresses: see dbgsyms.Symbols.'''
        if self._symbols is None:
            from .dbgsyms import Symbols
            self._symbols = Symbols(self)
        return self._symbols

    def bt(self, cpu=None, limit=64):
        '''The Backtrace of the vCPU's code, from the kernel into the program that called it: a list of
        Frame, innermost first. See dbgstack: each frame says how it was found and whether it is
        certain, and Backtrace.end why it ends.'''
        from .dbgstack import backtrace
        return backtrace(self, cpu, limit)

    @property
    def breakpoints(self):
        '''The breakpoints, by id.'''
        return [b for _, b in sorted(self._bps.items())]

    def _on_state(self, opaque, running, state):
        # main loop thread, BQL held: QEMU's VM change-state handler, every vCPU paused
        if running:
            self._stopped.clear()
            if self.stop_info is not None:      # resumed by gdb or the monitor, not by us
                self._save_regs()
                with self._lock:
                    self.stop_info = None
                    self._emit("continued", None)
            return
        if not self._lib.panda_debug_stopped():
            return
        with self._lock:
            hits = [(self._lib.panda_cpu_by_index(i), r) for i, r in sorted(self._why.items())
                    if i >= 0]
            hits.sort(key=lambda h: h[1] == [_ARRIVED])     # next()'s own stop after the others
            outside = self._why.pop(-1, None)
            self._why.clear()
            stepping = self._stepping
            mine = [h for h in hits if stepping is not None and
                    h[0].cpu_index == stepping.cpu_index]
            if mine or (hits and stepping is None):     # mine: a breakpoint or stop() in the step
                first = mine[0] if mine else hits[0]
                hits.remove(first)
                cpu, reason = first[0], _shown(first[1])
                kind = StopKind.BREAKPOINT if isinstance(reason, Breakpoint) else \
                    StopKind.STEP if first[1] == [_ARRIVED] else StopKind.CALLBACK
                if outside and kind is StopKind.STEP:       # an interrupt() that came with it
                    kind, reason = StopKind.INTERRUPT, "interrupt"
                hits.insert(0, first)
            elif stepping is not None:
                kind = StopKind.INTERRUPT if outside else StopKind.STEP
                cpu, reason = stepping, kind.value
            else:
                kind = StopKind.INTERRUPT if outside else StopKind.EXTERNAL
                # an interrupt's: a vCPU that was running code, if one was
                cpu = next((c for c in self.cpus() if outside and not c.halted),
                           self._panda.get_cpu())
                reason = kind.value
            s = Stop(cpu, self._panda.arch.get_pc(cpu), reason,
                     tuple((c, _shown(r)) for c, r in hits if c.cpu_index != cpu.cpu_index))
            s.kind = kind
            s.breakpoints = tuple(r for _, rs in hits for r in rs if isinstance(r, Breakpoint))
            s.callbacks = tuple(r for _, rs in hits for r in rs
                                if r is not _ARRIVED and not isinstance(r, Breakpoint))
            s.threads = frozenset(outside or ()) if kind is StopKind.INTERRUPT else \
                frozenset([self._by]) if kind is StopKind.STEP else frozenset()
            self.stop_info = s
            self._stopped.set()
            if not self._inside:
                self._emit("stopped", s)

    # ---- events
    def listen(self, stopped=None, continued=None, ended=None, current=False):
        '''
        Call stopped(stop) at each debug stop and continued(cpu) when the VM leaves one: cpu is the
        vCPU that step() runs alone, None when every vCPU runs. step() and cont() are one event
        each way, whatever they do inside; stops and resumes by an attached gdb are events too.
        ended() is called when panda.run() is about to return, which waits up to a second for it.
        With current=True, a VM that is at a stop already is the first event.

        Listeners run in order on one thread of the debugger's, so they can read, step and
        continue; another thread may have resumed the VM by then (dbg.stop_info is not stop).

        Returns:
            Listener: its remove() ends it
        '''
        import queue
        who = Listener(self, stopped, continued, ended)
        with self._lock:
            self._listeners.append(who)
            if self._events is None:
                self._events = queue.SimpleQueue()
                threading.Thread(target=self._deliver, args=(self._events,), daemon=True,
                                 name="panda.dbg events").start()
            if current and self.stop_info is not None and not self._inside:
                self._events.put(("stopped", (self.stop_info,), (who,)))
        return who

    def _unlisten(self, who):
        with self._lock:
            if who in self._listeners:
                self._listeners.remove(who)
                if not self._listeners:
                    self._events.put(None)
                    self._events = None

    def _emit(self, what, *args):
        # self._lock held
        if self._events is not None:
            self._events.put((what, args, tuple(self._listeners)))

    def _deliver(self, events):
        while (event := events.get()) is not None:
            what, args, listeners = event
            if callable(what):
                what()
            for who in listeners:
                fn = getattr(who, what)
                if fn is not None and who in self._listeners:       # not removed since
                    try:
                        fn(*args)
                    except Exception:
                        import traceback
                        traceback.print_exc()

    def _machine(self, runs):
        '''panda.run() is about to start the machine, or its machine has ended.'''
        if runs:
            self.ended = False
            self._stopped.clear()
            if -1 in self._why:         # interrupt() before the start
                self._panda.queue_main_loop_wait_fn(self._stop_now)
            return
        done = threading.Event()
        with self._lock:
            self.ended = True
            self.stop_info = None
            self._skip.clear()
            self._emit("ended")
            told = self._events
            if told is not None:
                told.put((done.set, (), ()))
        self._stopped.set()             # wait() returns
        if told is not None:
            done.wait(1)

    def _alive(self):
        if self.ended:
            raise RuntimeError("the machine has ended")

    # ---- waiting and resuming (a thread of its own)
    def wait(self, timeout=None):
        '''Block until the VM is in a debug stop; the Stop, or None on timeout and when the machine
        ends.'''
        if not self._stopped.wait(timeout):
            return None
        return self.stop_info

    def _resume(self, fn, *args):
        self.stop_info = None
        self._stopped.clear()
        self._panda.queue_main_loop_wait_fn(fn, list(args))

    def _leave(self, cpu):
        '''step() or cont() begins: cpu is the one vCPU that runs, None for all.'''
        self._save_regs()
        with self._lock:
            self._inside = True
            self._by = threading.current_thread()
            self._emit("continued", cpu)

    def _arrive(self):
        with self._lock:
            self._inside = False
            if not self._resuming:
                self._why.pop(-1, None)     # an interrupt() that came after the last stop
            if self.stop_info is not None:
                self._emit("stopped", self.stop_info)

    def _step_cpu(self, cpu):
        # main loop thread
        if not self._held() and self._lib.panda_debug_step_cpu(cpu) < 0:
            self._step_error = True
            self._stopped.set()

    def step(self, n=1, cpu=None, timeout=10):
        '''Run n instructions of the stopped vCPU (or of cpu), interrupts and timers held where
        the accelerator can; every other vCPU stays stopped. The last Stop: reason "step", or
        the breakpoint, stop() or interrupt() met on the way: arriving at a breakpoint is a hit, and
        ends it. TimeoutError when an instruction takes longer
        than timeout seconds (a halted vCPU waits for an interrupt); the VM is stopped then too.'''
        s = self.stop_info
        if s is None:
            raise RuntimeError("step: the VM is not in a debug stop")
        if n < 1:
            return s
        cpu = cpu or self.cpu
        self._leave(cpu)
        try:
            return self._steps(n, cpu, timeout)
        finally:
            self._arrive()

    def _steps(self, n, cpu, timeout=10, arrive=True):
        '''step(). arrive: a breakpoint where a step ends is hit then, not when the vCPU goes on.'''
        for _ in range(n):
            for _ in range(4):
                s, ran = self._step_once(cpu, timeout)
                if ran:
                    break
            if arrive and s.kind is StopKind.STEP:
                s = self._arrived(cpu, s, timeout)
            if s.kind is not StopKind.STEP:
                break
        return s

    def _step_once(self, cpu, timeout):
        '''(Stop, whether the vCPU ran). QEMU can end a step before its instruction: on a request to
        the vCPU, or a stop, that comes just then. The pc and registers are as they were then, which
        an instruction only leaves if it does nothing but jump to itself.'''
        self._stepping = cpu
        self._step_error = False
        before, pc, thread = self.stop_info, self.pc(cpu), self._thread(cpu) if self._bps else None
        registers = self._registers(cpu)
        site = self._skip.pop(cpu.cpu_index, None)
        self._resume(self._step_cpu, cpu)
        s = self._wait(timeout)
        self._alive()
        if s is None:                   # e.g. halted until an interrupt: back to a stop
            self._lib.panda_stop(RUN_STATE_DEBUG)
            self.wait(10)
        self._stepping = None
        self._lib.panda_debug_single_step(cpu, 0)
        if self._step_error:
            self.stop_info = before
            raise RuntimeError(f"step: {self._panda.accel.upper()} cannot single-step "
                               "this vCPU")
        at_hook = cpu.cpu_index in self._skip
        ran = s is None or s.kind is not StopKind.STEP or at_hook or registers is None or \
            self.pc(cpu) != pc or self._registers(cpu) != registers
        if site is not None and not at_hook:
            if not ran or s is not None and s.kind is StopKind.INTERRUPT and self.pc(cpu) == pc:
                self._skip[cpu.cpu_index] = site    # it ran nothing: still to be stepped over
            else:
                self._lib.panda_debug_skip_clear(cpu)   # the site's hooks ran before the stop
                if self._bps:
                    self._leaves(cpu, pc, thread)
        if s is None:
            raise TimeoutError(f"step: vCPU {cpu.cpu_index} ran no instruction (it may be halted, "
                               "waiting for an interrupt); stopped again")
        return s, ran

    def _registers(self, cpu):
        '''The general registers, as bytes to compare; None where their place is not known.'''
        name, env = self._panda.arch_name, self._panda.cpu_env(cpu)
        if name == "aarch64" and env.aarch64:
            field = "xregs"
        elif name in ("x86_64", "i386", "arm", "aarch64"):
            field = "regs"
        else:
            field = next((f for f in ("gpr", "active_tc") if hasattr(env, f)), None)
        if field is None:
            return None
        return bytes(self._ffi.buffer(self._ffi.addressof(env[0], field)))

    def _arrived(self, cpu, s, timeout):
        '''
        A step ended in s. At a breakpoint, run cpu into the address's hooks and stop it before the
        instruction, as a vCPU that runs there: the breakpoints apply their filters and conditions,
        and everyone's hooks have then run for this execution (the engine skips them on resume).
        '''
        pc = s.pc
        if not any(b.addr == pc and b.enabled for b in list(self._bps.values())) or \
                not self.read_some(pc, 1, cpu):     # its fetch faults: the hooks run after that
            return s

        def fire(c, tb, h):
            if c.cpu_index == cpu.cpu_index:
                self.stop(c, _ARRIVED)
        hook = self._panda.hook(pc)(fire)
        try:
            return self._steps(1, cpu, timeout, arrive=False)
        finally:
            if not self.ended:
                hook.delete()

    def _leaves(self, cpu, pc, thread):
        '''cpu took one step from a hook site at pc. If that did not complete the instruction (it is
        between two rounds of an x86 rep, or in the handler of an exception that returns to it), note
        it for _again().'''
        name, now, rounds = self._panda.arch_name, self.pc(cpu), None
        env = self._panda.cpu_env(cpu)
        unfinished = False
        if name in ("x86_64", "i386"):
            if _is_rep(self.read_some(pc, 15, cpu)):
                rounds = self._arch(cpu).get_reg(cpu, "RCX" if name == "x86_64" else "ECX")
            if now == pc:
                unfinished = rounds is not None
            elif self._panda.in_kernel(cpu):        # an exception's frame: [error code,] pc, cs
                size = self._panda.bits // 8
                data = self.read_some(self.sp(cpu), 3 * size, cpu)
                w = [int.from_bytes(data[i:i + size], "little") for i in range(0, len(data), size)]
                unfinished = any(a == pc and 0 < cs < 1 << 16 for a, cs in zip(w, w[1:]))
        elif name in ("aarch64", "arm") and now != pc and self._panda.in_kernel(cpu):
            if name == "aarch64" and env.aarch64:
                at = now - env.cp15.vbar_el[1]
                unfinished = env.elr_el[1] == pc and 0 <= at < 0x800 and at % 0x80 == 0
            else:       # abort mode: lr is 4 (prefetch) or 8 (data) past the instruction
                unfinished = env.uncached_cpsr & 0x1f == 0x17 and \
                    self._arch(cpu).get_reg(cpu, "LR") - pc in (4, 8)
        if unfinished:
            self._unfinished.setdefault(pc, {})[cpu.cpu_index] = _Left(thread, set(), rounds)
        elif pc in self._unfinished:
            self._unfinished[pc].pop(cpu.cpu_index, None)

    def _again(self, cpu, tb, bp):
        '''
        In bp's hook: whether cpu is not arriving, but back to complete the instruction that a
        stopped vCPU left (its hooks run again then), in the same thread. An exception has just returned here: x86 has EFLAGS.RF set and the block starts here
        (the flag is only exact there), AArch64 has the address in ELR. That is good for one hit of
        each breakpoint, but in a rep, which can be interrupted many times, for as long as its count
        does not go up.
        '''
        left = self._unfinished.get(bp.addr)
        if not left:
            return False
        thread, env, name = self._thread(cpu), self._panda.cpu_env(cpu), self._panda.arch_name
        if name in ("x86_64", "i386"):
            back = env.eflags & 1 << 16 and self._panda.tb_pc(cpu, tb) == bp.addr
        else:
            back = name == "arm" or not env.aarch64 or env.elr_el[1] == bp.addr
        for index, one in list(left.items()):
            if one.thread != thread:
                continue
            if back and one.rounds is not None:
                now = self._arch(cpu).get_reg(cpu, "RCX" if name == "x86_64" else "ECX")
                if now <= one.rounds:
                    left[index] = one._replace(rounds=now)
                    return True
            elif back and bp.id not in one.seen:
                one.seen.add(bp.id)
                return True
            left.pop(index, None)
        return False

    @property
    def can_break(self):
        '''Whether breakpoint() works on this machine: under TCG.'''
        return self._panda.accel == "tcg"

    @property
    def can_disassemble(self):
        '''Whether insns() and disas() work: capstone is there, and knows the architecture.'''
        try:
            _capstone(self._panda.arch_name, _capstone_module())
            return True
        except Exception:
            return False

    def _wait(self, timeout):
        '''wait(), where ^C stops the guest, as in gdb.'''
        try:
            return self.wait(timeout)
        except KeyboardInterrupt:
            self.interrupt()
            return self.wait(10)

    @property
    def can_step_over(self):
        '''Whether next() and finish() work on this machine: TCG, on x86_64, i386, aarch64 or arm.'''
        return self._panda.accel == "tcg" and self._panda.arch_name in _FLOWS

    def next(self, cpu=None, timeout=None):
        '''
        Step over: run one instruction of the stopped vCPU (or of cpu), and all of what it enters: a
        called function, a system call, an exception's handler, the wait for an interrupt (hlt,
        wfi), every round of an x86 rep.

        What it enters runs with every vCPU running, to a stop back at this level: the same guest
        thread at the next instruction, with the stack pointer as it was. Stop.cpu is the vCPU that
        the thread is on by then, which can be another one. The stack pointer identifies the thread:
        in the kernel by itself, as each thread and each vCPU's interrupt, exception and idle code
        has a stack of its own; in user mode with the address space, and for Linux with the thread's
        kernel stack, which a vfork's child does not share. So recursion, other threads and other
        processes do not end it. A call that does not come back here (longjmp, exit) does not end it
        either: a breakpoint, stop(), interrupt() or the timeout does. Any other instruction is a
        step().

        Args:
            timeout (float): seconds; None for no limit

        Returns:
            Stop: reason "step", or what stopped the VM on the way or where it ends: a breakpoint,
            stop() or interrupt()

        Raises:
            NotImplementedError: under KVM (no breakpoints) and on an architecture without it; see
                can_step_over
            TimeoutError: the VM is stopped then too
        '''
        return self._over_or_out(self._next, cpu, timeout)

    def finish(self, cpu=None, timeout=None):
        '''
        Step out: run the stopped vCPU (or cpu) until its function has returned. The stop is at the
        caller's next instruction.

        It does not unwind the stack. It runs the function's own instructions one at a time and
        what they enter as next() does, up to the return instruction, so it needs no symbols and no
        frame pointers, and a long loop in the function itself is slow (about 5,000 instructions
        a second). It relies on the function returning with a return instruction: x86 `ret` to just
        after a call; AArch64 `ret`; Arm `bx lr`, `mov pc, lr` or a load of pc from the stack.
        Tail calls are followed. In an exception's or system call's code outside any function, it
        ends after the return from the exception. Arguments, stops and errors are next()'s, and:

        Raises:
            RuntimeError: at an Arm `bx`/`mov pc` with another register, which may or may not be a
                return; the VM is stopped at it
        '''
        return self._over_or_out(self._finish, cpu, timeout)

    def _over_or_out(self, fn, cpu, timeout):
        import time
        if not self.can_step_over:
            raise NotImplementedError("panda.dbg: next() and finish() need TCG (KVM has no breakpoints)"
                                      f" and one of {', '.join(_FLOWS)}")
        s = self.stop_info
        if s is None:
            raise RuntimeError("next, finish: the VM is not in a debug stop")
        cpu = cpu or self.cpu
        _capstone_module()                  # raises before anything runs
        self._leave(None)
        try:
            return fn(cpu, None if timeout is None else time.monotonic() + timeout)
        finally:
            self._arrive()

    def _next(self, cpu, deadline):
        return self._over(cpu, self._flow(cpu), deadline)

    def _finish(self, cpu, deadline):
        near = set()            # (return address, stack pointer) of the calls stepped into
        for count in itertools.count(1):
            flow, pc = self._flow(cpu), self.pc(cpu)
            after = pc + flow.size
            if flow.kind == "unsure":
                raise RuntimeError(f"finish: can't tell whether `{flow.text}` at {pc:#x} is a return")
            if flow.near:       # x86 thunks: a call to code beside it, which drops the return address
                sp = self.sp(cpu)
                s = self._steps(1, cpu, _left(deadline))
                if s.pc != after:
                    near.add((after, sp))
            else:
                # The other vCPUs and interrupts are held in a step: let them run now and then, for
                # a loop that waits for one of them.
                s = self._over(cpu, flow, deadline, free=count % 256 == 0)
            if s.kind is not StopKind.STEP or flow.kind == "eret" and s.pc != after:
                return s
            cpu = s.cpu         # the thread may have moved
            if flow.kind == "return" and s.pc not in (pc, after):
                came = (s.pc, self.sp(cpu))
                if came in near:
                    near.remove(came)
                elif self._after_call(cpu, s.pc):
                    return s

    def _over(self, cpu, flow, deadline, free=False):
        '''next(): one instruction and what it enters. free: let every vCPU run meanwhile.'''
        sp, pc = self.sp(cpu), self.pc(cpu)
        after = pc + flow.size
        space = self._thread(cpu)[1]
        if flow.kind == "halt" or free and flow.kind == "other":
            return self._run_to(cpu, {after}, sp, space, deadline)
        while True:
            s = self._steps(1, cpu, _left(deadline))
            if s.kind is not StopKind.STEP or s.pc == after and flow.size:
                return s
            faulted = space is not None and self._panda.in_kernel(cpu)
            if flow.kind in ("call", "trap") or s.pc == pc and flow.kind == "other":    # pc: x86 rep
                back = {after}
            elif faulted or flow.kind == "other":       # in an exception's handler
                back = {pc, after}
            else:                                       # a jump, a return
                return s
            s = self._run_to(cpu, back, sp, space, deadline)
            if s.kind is not StopKind.STEP or s.pc != pc:
                return s
            cpu = s.cpu
            flow = self._flow(cpu)                      # the page is there now
            after = pc + flow.size

    def _run_to(self, cpu, addrs, sp, space, deadline):
        '''Run every vCPU until one is at one of addrs with this stack pointer and, in user mode,
        _user_thread(): the thread that cpu runs now, wherever the guest's scheduler puts it.'''
        index = cpu.cpu_index
        # a 32-bit x86 function may take its arguments off the stack (ret N)
        above = 256 if self._x86_bits(cpu) in (16, 32) else 0

        def fire(c, tb, h):
            if 0 <= self.sp(c) - sp <= above and (space is None or self._user_thread(c) == space):
                self.stop(c, _ARRIVED)
        hooks = []
        try:
            for a in addrs:
                hooks.append(self._panda.hook(a, kernel=space is None)(fire))
            for c in list(self._skip.values()):
                if c.cpu_index == index and self._flow(cpu).kind == "halt":
                    continue                # a step would wait for an interrupt with interrupts held
                s = self._steps(1, c, _left(deadline), arrive=False)
                if s.kind is not StopKind.STEP:
                    return s
                if c.cpu_index == index and s.pc in addrs:
                    return self._arrived(c, s, _left(deadline))
            self._skip.pop(index, None)     # the engine skips it once
            left = _left(deadline)
            self._resume(self._go)
            s = self._wait(left)
            self._alive()
            if s is None:
                self.interrupt()
                self.wait(10)
                raise TimeoutError(f"the thread that was on vCPU {index} did not come back to "
                                   f"{' or '.join(hex(a) for a in addrs)} in time; stopped again")
            return s
        finally:
            if not self.ended:
                for h in hooks:
                    h.delete()

    def _thread(self, cpu):
        '''What identifies the thread that cpu runs, at this depth of its stack: (stack pointer, None in
        the kernel or _user_thread()).'''
        return self.sp(cpu), None if self._panda.in_kernel(cpu) else self._user_thread(cpu)

    def _user_thread(self, cpu):
        '''
        What tells the thread that cpu runs in user mode from others with the same stack pointer:
        (address space, Linux's kernel stack of the thread or None). A vfork's child has its parent's
        address space and stack pointer, but not its kernel stack.
        '''
        asid = self._panda.current_asid(cpu)
        if not (self._panda.os or "").lower().startswith("linux"):
            return asid, None
        name, env = self._panda.arch_name, self._panda.cpu_env(cpu)
        if name == "aarch64":
            return asid, env.sp_el[1]
        if name == "arm":
            return asid, env.banked_r13[1]          # supervisor mode's
        # x86: the word that the kernel's entry code loads its stack pointer from
        if name == "i386":
            word = env.tr.base + 12                 # the TSS's sp1
        else:
            if self._stack_word is None or self._stack_word[0] != env.lstar:
                self._stack_word = env.lstar, self._find_stack_word(cpu, env.lstar)
            if self._stack_word[1] is None:
                return asid, None
            word = env.kernelgsbase + self._stack_word[1] & (1 << 64) - 1
        size = self._panda.bits // 8
        data = self.read_some(word, size, cpu)
        if not data and name == "x86_64":           # KPTI: the kernel's page table is beside it
            cr3 = env.cr[3]
            env.cr[3] = cr3 & ~0x1000
            try:
                data = self.read_some(word, size, cpu)
            finally:
                env.cr[3] = cr3
        return asid, int.from_bytes(data, "little") if len(data) == size else None

    def _find_stack_word(self, cpu, entry):
        '''x86_64 Linux: the per-CPU offset in `mov rsp, gs:[...]` of the system call entry, or None.'''
        import re
        code = self.read_some(entry, 160, cpu)
        m = re.search(rb"\x65\x48\x8b(?:\x24\x25|(\x25))(....)", code, re.S)
        if m is None:
            return None
        return int.from_bytes(m[2], "little", signed=True) + (entry + m.end() if m[1] else 0)

    def _flow(self, cpu):
        '''The Flow of the instruction at cpu's pc.'''
        cs = _capstone_module()
        pc = self.pc(cpu)
        name, extra, _, longest = self._code_mode(cpu, pc)
        md = self._flows.get((name, *extra))
        if md is None:
            md = self._flows[(name, *extra)] = _capstone(name, cs, extra)
            md.detail = True
        code = self.read_some(pc, longest, cpu)
        if not code:
            return Flow("unreadable", 0)
        i = next(md.disasm(code, pc, 1), None)
        if i is None:
            return Flow("other", longest) if name not in _X86 else Flow("jump", 0)
        return _FLOWS[self._panda.arch_name if name != "arm" else "arm"](cs, i)

    def _after_call(self, cpu, pc):
        '''Whether pc is where a return goes. x86 code also jumps with ret: then it is not just
        after a call.'''
        name, extra, _, _ = self._code_mode(cpu, pc)
        if name not in _X86:
            return True
        cs, md = _capstone_module(), self._flows[(name, *extra)]
        for n in range(2, 9):
            try:
                i = next(md.disasm(self.read(pc - n, n, cpu), pc - n, 1), None)
            except ValueError:
                return False
            if i is not None and i.size == n and i.group(cs.CS_GRP_CALL):
                return True
        return False

    def cont(self):
        '''Resume the guest: each vCPU stopped at a hook site first steps over it (as gdb steps
        over a breakpoint), then every vCPU runs. None, or the Stop met while stepping over. A
        breakpoint that a step arrived at has had its hit, and does not stop it again.'''
        if self.stop_info is None:
            raise RuntimeError("cont: the VM is not in a debug stop")
        self._leave(None)
        try:
            for cpu in list(self._skip.values()):
                s = self._steps(1, cpu, arrive=False)
                if s.kind is not StopKind.STEP:
                    return s
            self._resuming = True
            self.stop_info = None
        finally:
            self._arrive()
        self._resume(self._go)
        return None

    def _go(self):
        # main loop thread
        self._resuming = False
        if not self._held():
            self._lib.panda_cont()

    # ---- inspecting (while stopped; also fine from a callback)
    @property
    def panda(self):
        return self._panda

    @property
    def cpu(self):
        '''The vCPU that reads, steps and commands are for by default: the one that stopped, or
        focus()'s.'''
        if self._focus and (cpu := self._focus.get(threading.get_ident())) is not None:
            return cpu
        return self.stop_info.cpu if self.stop_info else self._panda.get_cpu()

    @contextlib.contextmanager
    def focus(self, cpu):
        '''In a with block: dbg.cpu is this vCPU, on this thread.'''
        me = threading.get_ident()
        before = self._focus.get(me)
        self._focus[me] = cpu
        try:
            yield
        finally:
            if before is None:
                del self._focus[me]
            else:
                self._focus[me] = before

    def cpus(self):
        '''The machine's vCPUs, by cpu_index.'''
        found = (self._lib.panda_cpu_by_index(i) for i in itertools.count())
        return list(itertools.takewhile(lambda c: c != self._ffi.NULL, found))

    def reg(self, name, cpu=None):
        '''A register's value: any name panda.arch.get_reg takes, or one of reg_groups()'s.'''
        cpu = cpu or self.cpu
        if isinstance(name, str) and name.upper() in _FLAGS:
            flags = self._flags_reg(cpu)
            if flags:
                return flags[1]
        return self._arch(cpu).get_reg(cpu, name)

    def regs(self, cpu=None):
        cpu = cpu or self.cpu
        arch = self._arch(cpu)
        return {n: arch.get_reg(cpu, n) for n in arch.registers}

    def reg_groups(self, cpu=None):
        '''
        The registers by group: {group: [Register(name, value, size)]}, size in bytes. "general"
        and "special" (the pc, the flags or status register, and what else the architecture has)
        everywhere; x86 also "segment" (the segments' bases) and "control".
        '''
        cpu = cpu or self.cpu
        arch, name = self._arch(cpu), self._panda.arch_name
        word = 4 if arch is not self._panda.arch else self._panda.bits // 8
        general, seen = [], set()
        for n, i in arch.registers.items():
            if isinstance(n, str) and i not in seen and i != arch.reg_pc:   # not the aliases
                seen.add(i)
                general.append(Register(n, arch.get_reg(cpu, n), word))
        pc = {"x86_64": "RIP", "i386": "EIP"}.get(name, "PC")
        special = [Register(pc, arch.get_pc(cpu), word)]
        flags = self._flags_reg(cpu)
        if flags:
            special.append(Register(*flags, 4))
        special += [Register(n, arch.get_reg(cpu, n), size or word)
                    for n, size in _SPECIAL.get(name, ())]
        groups = {"general": general, "special": special}
        if name in ("x86_64", "i386"):
            groups["segment"] = [Register(n, arch.get_reg(cpu, n), word) for n in arch.seg_names]
            groups["control"] = [Register(n, arch.get_reg(cpu, n), word)
                                 for n in ("CR0", "CR2", "CR3", "CR4")]
        return groups

    def set_reg(self, name, value, cpu=None):
        '''
        Set one of reg_groups()'s general registers, or the pc (RIP, EIP, PC).

        Raises:
            ValueError: for any other register, or a value that does not fit
        '''
        cpu, name = cpu or self.cpu, name.upper()
        arch = self._arch(cpu)
        groups = self.reg_groups(cpu)
        pc = groups["special"][0]
        is_pc = name in (pc.name, "PC")
        reg = pc if is_pc else next((g for g in groups["general"] if g.name.upper() == name), None)
        if reg is None:
            raise ValueError(f"can't set {name}: not a general register or the pc")
        if not 0 <= value < 1 << 8 * reg.size:
            raise ValueError(f"{name} holds {reg.size} bytes: {value:#x} does not fit")
        if not is_pc:
            arch.set_reg(cpu, reg.name, value)
            return
        arch.set_pc(cpu, value)
        if value != pc.value and self._skip.pop(cpu.cpu_index, None) is not None:
            self._lib.panda_debug_skip_clear(cpu)       # it leaves the hook site

    def _arch(self, cpu):
        '''panda.arch, or the AArch32 one while an aarch64 vCPU runs 32-bit code.'''
        arch = self._panda.arch
        if self._panda.arch_name == "aarch64" and not self._panda.cpu_env(cpu).aarch64:
            return arch.arm32
        return arch

    def _flags_reg(self, cpu):
        '''(name, value) of the flags register, put together from the parts QEMU keeps, or None.'''
        name = self._panda.arch_name
        if name in ("x86_64", "i386"):
            env = self._panda.cpu_env(cpu)
            return ("RFLAGS" if name == "x86_64" else "EFLAGS",
                    env.eflags | self._lib.cpu_cc_compute_all(env) | (env.df & 0x400) | 2)
        if name in ("aarch64", "arm"):
            env = self._panda.cpu_env(cpu)
            nzcv = ((env.NF & 0x80000000) | (env.ZF == 0) << 30 | (env.CF & 1) << 29 |
                    (env.VF & 0x80000000) >> 3)
            if name == "aarch64" and env.aarch64:
                return "PSTATE", nzcv | env.pstate | env.daif
            it = env.condexec_bits
            return "CPSR", (nzcv | env.uncached_cpsr | (env.QF & 1) << 27 | env.thumb << 5 |
                            (it & 3) << 25 | (it & 0xfc) << 8 | env.GE << 16 | (env.daif & 0x1c0))
        return None

    def word(self, cpu=None):
        '''The size of a stack word and a pointer in the code the vCPU runs.'''
        cpu = cpu or self.cpu
        if self._arch(cpu) is not self._panda.arch or self._x86_bits(cpu) in (16, 32):
            return 4
        return self._panda.bits // 8

    def _x86_bits(self, cpu):
        if self._panda.arch_name not in ("x86_64", "i386"):
            return None
        hflags = self._panda.cpu_env(cpu).hflags        # HF_CS64_MASK, HF_CS32_MASK
        return 64 if hflags & 1 << 15 else 32 if hflags & 1 << 4 else 16

    def _save_regs(self):
        '''Before the VM leaves a stop: what context() compares the next one with. Nothing until
        context() is used.'''
        if self._last_regs is None:
            return
        for c in self.cpus():
            try:
                self._last_regs[c.cpu_index] = {r.name: r.value for g in self.reg_groups(c).values()
                                                for r in g}
            except Exception:
                self._last_regs.pop(c.cpu_index, None)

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

    def read_some(self, addr, n, cpu=None):
        '''Up to n bytes at addr: those before the first page that can't be read.'''
        try:
            return self.read(addr, n, cpu)
        except ValueError:
            pass
        out = b""
        while len(out) < n:
            here = addr + len(out)
            try:
                out += self.read(here, min(n - len(out), _CHUNK - here % _CHUNK), cpu)
            except ValueError:
                break
        return out

    def disas(self, addr=None, n=5, cpu=None, thumb=None):
        '''n instructions at addr (default pc), as text, disassembled with capstone. See insns().'''
        return [f"{i.addr:#x}: {i.text}" for i in self.insns(addr, n, cpu=cpu, thumb=thumb)]

    def insns(self, addr=None, n=5, before=0, cpu=None, thumb=None):
        '''
        The instructions around addr (default pc), disassembled with capstone in the mode the vCPU
        is in (Arm or Thumb, 64- or 32-bit x86, AArch64 or AArch32).

        Args:
            addr (int): the first instruction; an odd address on Arm is a Thumb one
            n (int): how many, from addr on; fewer when the memory ends
            before (int): how many to give before addr as well. Where instructions vary in length
                they are a guess: a decoding of the bytes before addr that ends at it
            thumb (bool): Thumb (True) or Arm (False) code, whatever mode the vCPU is in

        Returns:
            list[Insn]: Insn(addr, raw, text)

        Raises:
            ValueError: if the memory at addr can't be read
        '''
        capstone = _capstone_module()
        cpu = cpu or self.cpu
        addr = self.pc(cpu) if addr is None else addr
        name, extra, unit, longest = self._code_mode(cpu, addr, thumb)
        if extra:
            addr &= ~1
        md = _capstone(name, capstone, extra)
        code = self.read_some(addr, longest * n, cpu)
        if not code and n > 0:
            raise ValueError(f"Failed to read guest memory at {addr:x}")
        return (self._insns_before(md, addr, before, unit, longest, cpu) +
                _decode(md, code, addr, n, unit))

    def _code_mode(self, cpu, addr, thumb=None):
        '''(arch, capstone modes, shortest, longest instruction) of the code cpu has at addr.'''
        name, extra = self._panda.arch_name, []
        if name == "arm" or self._arch(cpu) is not self._panda.arch:
            name = "arm"
            if thumb is None:
                thumb = addr & 1 or self._panda.cpu_env(cpu).thumb
            if thumb:
                extra = ["CS_MODE_THUMB"]
        elif name in ("x86_64", "i386"):
            name = {64: "x86_64", 32: "i386", 16: "i8086"}[self._x86_bits(cpu)]
        unit = 2 if extra or name.startswith("riscv") else 1 if name in _X86 else 4
        return name, extra, unit, 15 if unit == 1 else 4

    def _insns_before(self, md, addr, n, unit, longest, cpu):
        if n < 1:
            return []
        back = min(longest * n, addr)
        for size in dict.fromkeys((back, min(back, addr % _CHUNK))):    # else what is on addr's page
            try:
                code = self.read(addr - size, size, cpu) if size else b""
                break
            except ValueError:
                code = b""
        if unit == longest:
            return _decode(md, code, addr - len(code), n, unit)
        # Sweep from as far back as there is code; a sweep that steps over addr is no good, then one
        # from the next byte. Each address is decoded once: sweeps that meet go on as one.
        best, fewest, seen, base = [], None, set(), addr - len(code)
        for start in range(0, len(code), unit):
            at, found = start, []
            while at < len(code) and at not in seen:
                run = list(md.disasm_lite(code[at:at + 16 * longest], base + at, 16))
                for _, size, m, ops in run or [(0, unit, "(bad)", "")]:
                    if at in seen:
                        break
                    seen.add(at)
                    found.append(Insn(base + at, code[at:at + size], f"{m} {ops}".rstrip()))
                    at += size
            if at == len(code) and found:
                found = found[-n:]
                bad = sum(i.text == "(bad)" for i in found) + n - len(found)
                if fewest is None or bad < fewest:
                    best, fewest = found, bad
                if not bad:
                    break
        return best

    # ---- the view
    def context(self, *sections, cpu=None, file=None, color=None, width=None):
        '''
        Print where the VM is stopped: the reason and the vCPU, the process (when osi_isf is
        loaded), then the sections: "regs" (changes since the last stop marked with * and in
        colour), "code" (the instructions around pc) and "stack" (pointers followed). Changes are
        known from the first context() on. What can't be read is shown as such; nothing raises.

        Args:
            sections: which sections, in order; default dbg.context_sections
            cpu: the vCPU; default the one that stopped
            file: where to print; default sys.stdout
            color (bool): default: when file is a terminal and $NO_COLOR is not set
            width (int): cut lines to it; default the terminal's, no limit for other files
        '''
        from . import dbgview
        dbgview.show(self, sections, cpu, file, color, width)

    def context_text(self, *sections, cpu=None, color=False, width=None):
        '''What context() prints, as a str: plain and uncut unless color or width is given.'''
        from . import dbgview
        return dbgview.text(self, sections, cpu, color, width)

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

    def eval(self, expr, scope=None, cpu=None):
        '''A Python expression's value, where $<register> ($pc, $sp, $rax, ...) is the register's.'''
        cpu = cpu or self.cpu
        return self._compiled(expr)(cpu, {"cpu": cpu, **(scope or {})})

    def condition(self, expr, scope=None):
        '''
        An expression as eval() takes it, compiled, as a function of the vCPU: for breakpoint()'s
        cond. `cpu` in it is that vCPU.

        Raises:
            SyntaxError
        '''
        value = self._compiled(expr)
        return lambda cpu: value(cpu, {**(scope or {}), "cpu": cpu})

    def _compiled(self, expr):
        import re
        code = compile(re.sub(r"\$(\w+)", r"__reg('\1')", expr.strip()), "<expression>", "eval")
        return lambda cpu, scope: eval(
            code, {**scope, "__reg": lambda name: self._reg_value(name, cpu)})

    def _reg_value(self, name, cpu=None):
        n, cpu = name.upper(), cpu or self.cpu
        return self.sp(cpu) if n == "SP" else self.reg(n, cpu)

    def sp(self, cpu=None):
        '''The stack pointer.'''
        cpu = cpu or self.cpu
        arch = self._arch(cpu)
        return arch.get_reg(cpu, next(n for n, i in arch.registers.items()
                                      if i == arch.reg_sp and isinstance(n, str)))

    def _describe(self, s):
        if s is None:
            return "no stop"
        line = f"vCPU {s.cpu.cpu_index} stopped at {s.pc:#x}{self._named(s.pc, s.cpu)}: {s.reason}"
        try:
            line += "\n  " + self.disas(s.pc, 1, s.cpu)[0]
        except Exception:
            pass
        return line

    def _named(self, addr, cpu=None):
        '''" <name+0x12>" for what is shown at a stop, once dbg.symbols is in use; else "".'''
        name = self._symbols and self._symbols.name(addr, cpu)
        return f" <{name}>" if name else ""

    def _where(self, arg, scope, code=False):
        from .dbgstack import resolve
        return resolve(self, arg, scope, code)

    def _cmd_break(self, arg, scope, timeout):
        from .dbgstack import named
        bp = self.breakpoint(named(arg, scope) or int(self.eval(arg, scope)))
        return f"breakpoint {bp.id} at {bp.addr:#x}" + (f" ({bp.name})" if bp.name else "")

    def _cmd_delete(self, arg, scope, timeout):
        for i in [int(a) for a in arg.split()] or list(self._bps):
            if i in self._bps:
                self._bps[i].delete()
        return None if arg else "all breakpoints deleted"

    def _cmd_context(self, arg, scope, timeout):
        from . import dbgview
        if arg in ("on", "off"):
            self.context_on_stop = arg == "on"
            return f"context at each stop: {arg}"
        return dbgview.for_file(self, arg.split())

    def _cmd_info(self, arg, scope, timeout):
        what = arg.split()
        if what and what[0] in ("r", "reg", "registers"):
            regs = self.regs() if len(what) == 1 else {r.upper(): self._reg_value(r)
                                                         for r in what[1:]}
            return "\n".join(f"{n:<8} {v:#x}" for n, v in regs.items())
        if what and what[0] in ("b", "break", "breakpoints"):
            return "\n".join(f"{bp.id}  {bp.addr:#x}  {bp.name + '  ' if bp.name else ''}hits {bp.hits}"
                             + ("" if bp.enabled else "  disabled") for bp in self.breakpoints) \
                or "no breakpoints"
        if what and what[0] in ("sym", "symbol") and len(what) == 2:
            addr = self._where(what[1], scope)
            return f"{addr:#x}: {self.symbols.name(addr) or 'no symbol'}"
        if what and what[0] in ("files", "sharedlibrary"):
            return "\n".join(repr(i) for i in self.symbols.images()) or "no program files known"
        return "info r [reg...] | info b | info sym ADDR | info files"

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
        return self._describe(self.step(int(self.eval(arg, scope)) if arg else 1))

    def _cmd_nexti(self, arg, scope, timeout):
        n, cpu = int(self.eval(arg, scope)) if arg else 1, self.cpu
        for _ in range(n):
            s = self.next(cpu)
            if s.kind is not StopKind.STEP:
                break
            cpu = s.cpu
        return self._describe(s)

    def _cmd_finish(self, arg, scope, timeout):
        return self._describe(self.finish())

    def _cmd_print(self, arg, scope, timeout):
        v = self.eval(arg, scope)
        return f"{v:#x} ({v})" if isinstance(v, int) else repr(v)

    def _cmd_disas(self, arg, scope, timeout):
        a = arg.split()
        addr = self._where(a[0], scope, True) if a else None
        return "\n".join(self.disas(addr, int(a[1]) if len(a) > 1 else 8))

    def _cmd_bt(self, arg, scope, timeout):
        from .dbgstack import cmd_bt
        return cmd_bt(self, arg)

    def _cmd_list(self, arg, scope, timeout):
        from .dbgstack import cmd_list
        return cmd_list(self, arg, scope)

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
        addr = self._where(arg, scope, fmt == "i")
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

    def serve_dap(self, port=4711, host="127.0.0.1", path=None, allow_remote=False):
        '''
        Serve the Debug Adapter Protocol, so that an editor can attach to this machine: stops,
        registers, memory, disassembly, stepping, breakpoints and the prompt's commands. See
        pandare2.dap. One client at a time; it can come and go.

        Whoever can connect can run Python in this process, as you: the editor's console is
        dbg.repl()'s prompt. On a loopback address that is every user and process of this computer.
        A Unix socket (path) is made with mode 0600: only you can connect.

        Args:
            port (int): the TCP port; 0 picks a free one, in the server's `address`
            host (str): the address to listen on. One that is not loopback needs allow_remote=True
                too: everyone who can reach it then has your account, with no password and no
                encryption. Forward the port over ssh instead
            path (str): listen on a Unix socket there, not on TCP

        Returns:
            pandare2.dap.Server: its `address`, and close()
        '''
        from .dap import Server
        return Server(self, port, host, path, allow_remote)

    def repl(self, banner=None):
        '''
        An interactive prompt at the stop: Python with dbg, panda, cpu and stop in scope, and
        gdb-style shorthand (dbg.cmd): b ADDR, d N, delete, info b, c, si [N], ni [N] (step over),
        finish (step out), x/NFU ADDR, x/Ni $pc, info r [REG...], p EXPR, disas [ADDR [N]],
        ctx [SECTION...], bt [N], list [NAME|FILE:LINE|#FRAME], info sym ADDR, info files. ADDR can be a
        symbol's name. A line that is one of these runs as the command; any other line is
        Python (write (c) or print(c) for a Python name c).

        Each stop is shown with context(); `ctx off` (dbg.context_on_stop = False) ends that, and
        dbg.context_sections says which sections.
        '''
        scope = dict(dbg=self, panda=self._panda, cpu=self.cpu, stop=self.stop_info)
        prompt = _Prompt(self, scope)
        listener = self.listen(stopped=prompt.stopped)
        try:
            if banner is None:
                banner = prompt.show() or ""
            try:
                from IPython.terminal.embed import InteractiveShellEmbed
            except ImportError:
                prompt.console(banner)
            else:
                prompt.ipython(InteractiveShellEmbed, banner)
        finally:
            listener.remove()

    def is_cmd(self, line):
        '''Whether the prompt takes a line as a command (cmd()), not as Python.'''
        import re
        words = line.strip().split(None, 1)
        if not words:
            return False
        v = words[0]
        if v.startswith("x/"):
            return re.fullmatch(r"x/\d*[xduoticsabhwg]{0,2}", v) is not None and len(words) > 1
        return v in _SHORTHAND and (len(words) > 1 or v not in _NEEDS_ARG) and \
            not re.match(r"\s*\w+\s*(=|\(|\.|\[)", line)


class _Prompt:
    '''repl()'s: runs a line, and shows each stop once, after the line that made it or, for one
    that comes while the prompt waits, when it happens.'''

    def __init__(self, dbg, scope):
        self.dbg, self.scope = dbg, scope
        self.lock = threading.RLock()
        self.busy = False       # a line is running: it shows its stop itself
        self.shown = None       # the last stop shown

    def show(self):
        '''The text for a stop that has not been shown, else None.'''
        with self.lock:
            s = self.dbg.stop_info
            if s is None or s is self.shown:
                return None
            self.shown = s
            self.scope.update(cpu=s.cpu, stop=s)
            if not self.dbg.context_on_stop:
                return self.dbg._describe(s)
            from . import dbgview
            return dbgview.for_file(self.dbg)

    def stopped(self, stop):
        with self.lock:
            text = None if self.busy else self.show()
            if text:
                print("\n" + text, flush=True)

    def before(self, *_):
        with self.lock:
            self.busy = True

    def after(self, *_):
        with self.lock:
            self.busy = False
            text = self.show()
            if text:
                print(text, flush=True)

    def command(self, line):
        '''Run a shorthand line and print its output, but not a new stop: after() shows it.'''
        was = self.dbg.stop_info
        try:
            out = self.dbg.cmd(line, self.scope)
        except Exception as e:
            out = f"{type(e).__name__}: {e}"
        now = self.dbg.stop_info
        if out and (now is None or now is was):
            print(out)

    def console(self, banner):
        import code
        prompt = self

        class Console(code.InteractiveConsole):
            def push(self, line, *a, **kw):
                prompt.before()
                try:
                    if self.buffer or not prompt.dbg.is_cmd(line):
                        return super().push(line, *a, **kw)
                    prompt.command(line)
                    return False
                finally:
                    prompt.after()
        if banner:
            print(banner, flush=True)
        try:
            Console(self.scope).interact(banner="")
        except SystemExit:          # exit() leaves the prompt, not the script
            pass

    def ipython(self, shell, banner):
        def shorthand(lines):
            if len(lines) == 1 and self.dbg.is_cmd(lines[0]):
                return [f"_dbg_command({lines[0].strip()!r})\n"]
            return lines
        self.scope["_dbg_command"] = self.command
        sh = shell(user_ns=self.scope, banner1=banner + "\n")
        sh.input_transformers_cleanup.append(shorthand)
        sh.events.register("pre_run_cell", self.before)
        sh.events.register("post_run_cell", self.after)
        sh()


def _shown(reasons):
    '''The reason to report of those one vCPU stopped for: the last that is not next()'s own.'''
    return next((r for r in reversed(reasons) if r is not _ARRIVED), "step")


def _is_rep(code):
    '''Whether x86 code starts with a string instruction that has a rep prefix.'''
    import re
    return re.match(rb"[\x26\x2e\x36\x3e\x64-\x67\xf0]*[\xf2\xf3][\x26\x2e\x36\x3e\x40-\x4f\x64-\x67\xf2\xf3]*"
                    rb"[\x6c-\x6f\xa4-\xa7\xaa-\xaf]", code) is not None


def _left(deadline):
    '''Seconds to next()'s or finish()'s deadline, None for none.'''
    import time
    if deadline is None:
        return None
    if (left := deadline - time.monotonic()) <= 0:
        raise TimeoutError("next, finish: not done in time; the VM is stopped")
    return left


def _flow_x86(cs, i):
    kind, near = "other", False
    if i.mnemonic.split()[-1] in ("hlt", "mwait"):
        kind = "halt"
    elif i.group(cs.CS_GRP_CALL):
        kind = "call"
        to = i.operands[0]
        near = to.type == cs.x86.X86_OP_IMM and abs(to.imm - i.address) < 64
    elif i.group(cs.CS_GRP_INT):
        kind = "trap"
    elif i.group(cs.CS_GRP_IRET):
        kind = "eret"
    elif i.group(cs.CS_GRP_RET):
        kind = "return"
    elif i.group(cs.CS_GRP_JUMP):
        kind = "jump"
    return Flow(kind, i.size, near)


def _flow_arm64(cs, i):
    kind = "other"
    if i.mnemonic in ("wfi", "wfe", "wfit", "wfet"):
        kind = "halt"
    elif i.mnemonic.startswith("eret"):
        kind = "eret"
    elif i.group(cs.CS_GRP_CALL):
        kind = "call"
    elif i.mnemonic in ("svc", "brk"):
        kind = "trap"
    elif i.group(cs.CS_GRP_RET) or i.mnemonic == "br" and i.op_str == "x30":
        kind = "return"
    elif i.group(cs.CS_GRP_JUMP):
        kind = "jump"
    return Flow(kind, i.size)


def _flow_arm(cs, i):
    import re
    name, ops = i.mnemonic.split(".")[0], i.op_str
    kind = "other"
    if name.startswith(("wfi", "wfe")):
        kind = "halt"
    elif i.group(cs.CS_GRP_CALL):
        kind = "call"
    elif name.startswith(("svc", "bkpt")):
        kind = "trap"
    elif name.startswith("rfe") or ops.endswith("^") and "pc" in ops or \
            name.startswith(("subs", "movs")) and ops.startswith("pc, lr"):
        kind = "eret"
    elif cs.arm.ARM_REG_PC in i.regs_access()[1]:
        if ops in ("lr", "pc, lr") or name.startswith("pop") or \
                re.match(r"(pc, \[sp|(sp|fp|r11)!?, \{)", ops):
            kind = "return"
        elif name.startswith("bx") or re.fullmatch(r"pc, \w+", ops):
            kind = "unsure"
        else:
            kind = "jump"
    elif i.group(cs.CS_GRP_JUMP):
        kind = "jump"
    return Flow(kind, i.size, False, f"{i.mnemonic} {ops}")


def _capstone_module():
    try:
        import capstone
    except ImportError:
        raise RuntimeError("panda.dbg needs the capstone package to disassemble") from None
    return capstone


def _capstone(arch, cs, extra=[]):
    '''A capstone disassembler for a PANDA arch name.'''
    if arch not in _CS:
        raise NotImplementedError(f"panda.dbg.disas: no capstone mode for {arch}")
    a, mode = _CS[arch]
    return cs.Cs(getattr(cs, a), _mode(cs, mode + extra))


def _decode(md, code, addr, n, unit):
    '''Up to n instructions from code; "(bad)" for each unit that is none.'''
    out, at = [], 0
    while len(out) < n and at + unit <= len(code):
        for a, size, m, ops in md.disasm_lite(code[at:], addr + at, n - len(out)):
            out.append(Insn(a, code[at:at + size], f"{m} {ops}".rstrip()))
            at += size
        if len(out) < n and at + unit <= len(code):
            out.append(Insn(addr + at, code[at:at + unit], "(bad)"))
            at += unit
    return out


def _mode(cs, names):
    m = 0
    for n in names:
        m |= getattr(cs, n)
    return m


# arch -> (capstone arch, capstone mode flags); loongarch64 needs capstone 6
_CS = {
    "x86_64": ("CS_ARCH_X86", ["CS_MODE_64"]),
    "i386": ("CS_ARCH_X86", ["CS_MODE_32"]),
    "i8086": ("CS_ARCH_X86", ["CS_MODE_16"]),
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


_ARRIVED = object()                     # stop()'s reason for the end of next()
# arch -> how to read an instruction's Flow; next() and finish() work on these
_FLOWS = {"x86_64": _flow_x86, "i386": _flow_x86, "aarch64": _flow_arm64, "arm": _flow_arm}
_SHORTHAND = {
    "b": Debugger._cmd_break, "break": Debugger._cmd_break,
    "d": Debugger._cmd_delete, "delete": Debugger._cmd_delete,
    "info": Debugger._cmd_info, "i": Debugger._cmd_info,
    "c": Debugger._cmd_cont, "continue": Debugger._cmd_cont,
    "si": Debugger._cmd_stepi, "stepi": Debugger._cmd_stepi,
    "ni": Debugger._cmd_nexti, "nexti": Debugger._cmd_nexti, "finish": Debugger._cmd_finish,
    "p": Debugger._cmd_print, "print": Debugger._cmd_print,
    "ctx": Debugger._cmd_context, "context": Debugger._cmd_context,
    "disas": Debugger._cmd_disas, "bt": Debugger._cmd_bt, "list": Debugger._cmd_list,
}
_NEEDS_ARG = {"b", "break", "d", "p", "print", "info", "i"}
_BIG_ENDIAN = {"mips", "mips64", "ppc", "ppc64"}
_X86 = {"x86_64", "i386", "i8086"}
_FLAGS = {"RFLAGS", "EFLAGS", "PSTATE", "CPSR"}
_CHUNK = 1024                           # the smallest target page
# arch -> (register, size in bytes, 0 for a word) in the "special" group, after the pc and flags
_SPECIAL = {**{a: (("HI", 0), ("LO", 0), ("CP0_STATUS", 4))
               for a in ("mips", "mipsel", "mips64", "mips64el")},
            **{a: (("LR", 0), ("CTR", 0), ("MSR", 0)) for a in ("ppc", "ppc64")}}
