"""Shared pieces of the system-call stress tests (syscall_pressure, syscall_evict_age,
syscall_unload, syscall_rr, syscall_skip): syscalls2's calls with the engine's call ids, the
engine's pairing counters, the guest's ftrace raw_syscalls, the test programs.

Only the x86_64, aarch64 (and its 32-bit tasks), arm, riscv64 and riscv32 register conventions are
read.
"""
import base64
import importlib
import os
import re
import threading
from collections import namedtuple

PANDA_TEST = None   # a module of the guest tests

T = "/sys/kernel/tracing"
CHILD = 1 << 4                          # PANDA_SYSCALL_CHILD
M32 = (1 << 32) - 1
STATS = ("entries", "kept", "paired", "restarts", "children", "ended", "elsewhere", "misses",
         "evicted", "not_kept", "resolves", "call_key", "pending")
CDEF = ("bool syscalls2_current_call(void *cpu, uint64_t *id, uint32_t *flags);"
        "typedef struct { uint64_t " + ", ".join(STATS) + "; } PandaSyscallStats;"
        "void panda_syscall_stats(PandaSyscallStats *out);")
# getpid, futex, nanosleep and clock_nanosleep per ABI ("arm": a 32-bit task)
NR = {"x86_64": dict(getpid=39, getppid=110, futex=202, sleeps={35, 230}),
      "aarch64": dict(getpid=172, getppid=173, futex=98, sleeps={101, 115}),
      "riscv64": dict(getpid=172, getppid=173, futex=98, sleeps={101, 115}),
      "riscv32": dict(getpid=172, getppid=173, futex=422, sleeps={407}),
      "arm": dict(getpid=20, getppid=64, futex=240, sleeps={162, 265, 407})}

Call = namedtuple("Call", "kind cpu id flags nr args ret")
ENTER, RETURN = "enter", "return"


def program(name, build):
    return base64.b64decode(importlib.import_module(f"{name}_programs").PROGRAMS[build])


def engine(panda):
    """(ffi, lib) for the engine's pairing counters (panda_syscall_stats)."""
    from cffi import FFI
    ffi = FFI()
    ffi.cdef(CDEF)
    return ffi, ffi.dlopen(panda.libpanda_path, ffi.RTLD_NOW | ffi.RTLD_GLOBAL)


def stats(ffi, lib):
    s = ffi.new("PandaSyscallStats *")
    lib.panda_syscall_stats(s)
    return {k: getattr(s, k) for k in STATS}


def abi_of(panda, cpu, arch):
    if arch == "aarch64" and not panda.cpu_env(cpu).aarch64:
        return "arm"
    return arch


def regs(panda, cpu, abi):
    """(the six argument registers, the return register) of a system call"""
    env = panda.cpu_env(cpu)
    if abi == "x86_64":
        r = env.regs
        return [r[7], r[6], r[2], r[10], r[8], r[9]], r[0]
    if abi == "aarch64":
        return [env.xregs[i] for i in range(6)], env.xregs[0]
    if abi in ("riscv64", "riscv32"):
        return [env.gpr[10 + i] for i in range(6)], env.gpr[10]
    if abi == "arm":
        # also a 32-bit task on aarch64: AArch32 state lives in env.regs
        return [env.regs[i] & M32 for i in range(6)], env.regs[0] & M32
    raise NotImplementedError(abi)


def signed(v, abi):
    bits = 32 if abi in ("arm", "riscv32") else 64
    v &= (1 << bits) - 1
    return v - (1 << bits) if v >> (bits - 1) else v


class Sc2Calls:
    """Every call syscalls2 reports while on: Call(kind, vCPU, the engine's id, flags, number,
    arguments, return value). Subscribes on_all_sys_enter2/return2 under the given names."""

    def __init__(self, panda, arch, ffi, lib, suffix="", observe_only=True, when=None):
        self.panda, self.arch, self.ffi = panda, arch, ffi
        # syscalls2_current_call is the plugin's: this handle keeps the plugin's library mapped
        self.lib = ffi.dlopen(os.path.join(panda.get_plugin_path(),
                                           f"libpanda-syscalls2_{panda.arch_name}-softmmu.so"))
        self.on = False
        self.when = when or (lambda: True)
        self.calls = []
        self.tls = threading.local()

        @panda.ppp("syscalls2", "on_all_sys_enter2", name="sclib_enter" + suffix,
                   observe_only=observe_only)
        def enter(cpu, pc, call, ctx):
            if self.on and self.when():
                self.record(ENTER, cpu, ctx)

        @panda.ppp("syscalls2", "on_all_sys_return2", name="sclib_return" + suffix,
                   observe_only=observe_only)
        def ret(cpu, pc, call, ctx):
            if self.on and self.when():
                self.record(RETURN, cpu, ctx)

    def record(self, kind, cpu, ctx):
        t = self.tls
        if not hasattr(t, "idp"):
            t.idp, t.flp = self.ffi.new("uint64_t *"), self.ffi.new("uint32_t *")
        ok = self.lib.syscalls2_current_call(
            self.ffi.cast("void *", int(self.panda.ffi.cast("uintptr_t", cpu))), t.idp, t.flp)
        abi = abi_of(self.panda, cpu, self.arch)
        args, ret = regs(self.panda, cpu, abi)
        self.calls.append(Call(kind, cpu.cpu_index, t.idp[0] if ok else None,
                               t.flp[0] if ok else None, ctx.no,
                               tuple(args) if kind == ENTER else None,
                               signed(ret, abi) if kind == RETURN else None))

    def close(self):
        """Let go of the plugin's library (an unload can then unmap it)"""
        self.ffi.dlclose(self.lib)
        self.lib = None

    def start(self):
        self.calls = []
        self.on = True

    def stop(self):
        self.on = False
        return self.calls


LINE = re.compile(r"^\s*(.*)-(\d+)\s+\[(\d+)\]\s+\S+\s+(\d+\.\d+): sys_(enter|exit): NR (-?\d+) "
                  r"(?:\(([0-9a-f, ]*)\)|= (-?\d+))$")


def ftrace_setup(agent, ncpu):
    agent.run(f"echo 0 > {T}/tracing_on; echo {32768 // ncpu} > {T}/buffer_size_kb; "
              f"echo global > {T}/trace_clock; echo 8192 > {T}/saved_cmdlines_size; "
              f"echo 1 > {T}/events/raw_syscalls/enable")


def ftrace_run(agent, cmd):
    """Run cmd with ftrace on; its exit status (a string)"""
    _, out = agent.run(f"echo > {T}/trace; echo 1 > {T}/tracing_on; {cmd}; rc=$?; "
                       f"echo 0 > {T}/tracing_on; echo rc=$rc")
    return out.decode(errors="replace").rsplit("rc=", 1)[-1].strip()


def ftrace_events(agent, ncpu):
    """The kernel's sys_enter/sys_exit events, per task in time order, and the overrun count"""
    tasks, overrun = {}, 0
    for c in range(ncpu):
        agent.run(f"cat {T}/per_cpu/cpu{c}/trace > /tmp/trace")
        text = agent.get("/tmp/trace").decode(errors="replace")
        st = agent.get(f"{T}/per_cpu/cpu{c}/stats").decode()
        overrun += sum(int(m) for m in re.findall(r"(?:overrun|dropped events): (\d+)", st))
        for line in text.splitlines():
            m = LINE.match(line)
            if not m:
                continue
            comm, pid, cpu, ts, kind, nr, args, ret = m.groups()
            tasks.setdefault(int(pid), []).append(dict(
                comm=comm.strip(), cpu=int(cpu), ts=float(ts), kind=kind, nr=int(nr),
                args=[int(a, 16) for a in args.split(", ")] if args else None,
                ret=int(ret) if ret is not None else None))
    for evs in tasks.values():
        evs.sort(key=lambda f: f["ts"])
    return tasks, overrun


def kernel_calls(tasks, pred):
    """The kernel's calls whose enter satisfies pred(enter): [(enter, exit or None)]"""
    out = []
    for evs in tasks.values():
        for k, f in enumerate(evs):
            if f["kind"] == "enter" and pred(f):
                nxt = evs[k + 1] if k + 1 < len(evs) else None
                out.append((f, nxt if nxt and nxt["kind"] == "exit" else None))
    return out


def returns_by_id(calls):
    by = {}
    for c in calls:
        if c.kind == RETURN and c.id is not None and not (c.flags & CHILD):
            by.setdefault(c.id, []).append(c)
    return by


def env_flag(name):
    return os.environ.get(name, "") not in ("", "0")
