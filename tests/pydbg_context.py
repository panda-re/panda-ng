"""panda.dbg's context view, and the calls a debugger frontend needs under it.

Run: panda-python tests/pydbg_context.py <dir>/busybox-<arch>.json [--smp N] [--isf ISF] [--sample FILE]
(an image from tests/mkbusybox.py; the machine is tests/testmachine.py's. The ISF defaults to
linux_builder's beside the image's kernel. --sample writes one view to FILE.txt and FILE.ansi)

At stops in the kernel's read entry, made by `cat /proc/version` through the agent:
- stops: Stop.kind, breakpoints and hit_ids for a breakpoint, two breakpoints at one address,
  stop() with the reason "step", a step and an interrupt; the tuple is as before;
- an idle guest: step() ends in a stop, or says why not;
- listeners: two of them see the same events in order, one per step(n) and cont(); one that raises
  disturbs nobody; one that continues the guest itself; nothing after remove();
- cpus(); reg_groups(): sizes, the same values as regs(), the flags as the gdbstub reports them;
- insns(): the marked instruction is at pc, the ones before end at it;
- context(): the sections, the registers marked as changed are those that changed, nothing is
  coloured or cut in a file, colour and width on a terminal, $NO_COLOR, a stack and a pc that
  can't be read, no process and no osi loaded until osi_isf is, then `dd`;
- repl(): the view at the start, after si and c, and for a stop that comes while the prompt
  waits; `ctx off`.
The time to make one view is printed as PYDBG-TIMING.
"""
import argparse
import ctypes
import io
import json
import os
import re
import sys
import threading
import time

from testlib import Checks
from testmachine import Agent, Machine

PANDA_TEST = dict(area="debugger", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64"], plugins=["hooks", "osi", "osi_isf"],
                  variants=dict(smp=[1, 4]), timeout=600)

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
ap.add_argument("--isf")
ap.add_argument("--sample")
opt = ap.parse_args()
m = Machine(opt.image, smp=opt.smp)
arch = m.arch
KSYM = {"x86_64": "__x64_sys_read", "aarch64": "__arm64_sys_read"}[arch]
SP, PC, FLAGS = {"x86_64": ("RSP", "RIP", "RFLAGS"), "aarch64": ("SP", "PC", "PSTATE")}[arch]
kernel = m.image["extra_args"][m.image["extra_args"].index("-kernel") + 1]
isf = opt.isf or os.path.join(os.path.dirname(kernel),
                              f"cosi.{os.path.basename(kernel).rsplit('.', 1)[1]}.json.xz")
panda = m.panda()
agent = Agent(panda)
C = Checks(arch)
ESC = re.compile(r"\x1b\[[0-9;]*m")


class Terminal(io.StringIO):
    def isatty(self):
        return True


def guest(cmd="cat /proc/version"):
    t = threading.Thread(target=agent.run, args=(cmd,), daemon=True)
    t.start()
    return t


def marked(view):
    """The registers a view marks as changed."""
    return set(re.findall(r"\*(\w+) +0x", view))


def gdb_flags(cpu):
    """The flags register as QEMU's gdbstub reports it."""
    ffi, lib = panda.ffi, panda.libpanda
    read = ctypes.CDLL(panda.libpanda_path).gdb_read_register
    read.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    buf = lib.g_byte_array_new()
    try:
        n = read(int(ffi.cast("uintptr_t", cpu)), int(ffi.cast("uintptr_t", buf)),
                 {"x86_64": 17, "aarch64": 33}[arch])
        return int.from_bytes(ffi.buffer(buf.data, n), "little")
    finally:
        lib.g_byte_array_free(buf, True)


def stops(dbg, ksym):
    from pandare2.dbg import StopKind
    a = dbg.breakpoint(ksym, kernel=True)
    b = dbg.breakpoint(ksym, kernel=True)
    C.check("breakpoint ids", (a.id, b.id) == (1, 2) and dbg.breakpoints == [a, b], dbg.breakpoints)
    seen, second = [], []
    raising = dbg.listen(stopped=lambda s: 1 / 0)
    one = dbg.listen(stopped=lambda s: seen.append(s),
                     continued=lambda c: seen.append(c and c.cpu_index))
    two = dbg.listen(stopped=lambda s: second.append(s))
    t = guest()
    s = dbg.wait(30)
    cpu, pc, reason, others = s
    C.check("a stop at two breakpoints", s.kind is StopKind.BREAKPOINT and sorted(s.hit_ids) == [1, 2]
            and reason in (a, b) and pc == ksym, (s, s.kind, s.hit_ids))
    b.delete()
    C.check("a deleted breakpoint leaves the list", dbg.breakpoints == [a], dbg.breakpoints)
    st = dbg.step(5)
    C.check("a step's stop", st.kind is StopKind.STEP and st.reason == "step" and st.hit_ids == (),
            (st, st.kind))
    a.delete()

    @panda.hook(ksym, kernel=True)
    def named_step(cpu, tb, h):
        dbg.stop(cpu, "step")
    dbg.cont()
    u = dbg.wait(30)
    C.check("stop() from a callback, whatever its reason", u.kind is StopKind.CALLBACK and
            u.reason == "step", (u, u.kind))
    named_step.delete()
    dbg.cont()
    t.join(60)
    time.sleep(0.2)
    want = [s, cpu.cpu_index, st, None, u, None]
    C.check("a listener: one event each way for step(5) and cont()", seen == want and
            [x is y for x, y in zip(seen, want)] == [True] * 6, seen)
    C.check("every listener is called, after one that raises too", second == [s, st, u], second)
    for x in (raising, one, two):
        x.remove()

    # a listener that resumes the guest itself
    ends = []

    def go(stop):
        try:
            ends.append(dbg.step(2).kind)
        finally:
            dbg.cont()
    who = dbg.listen(stopped=lambda s: go(s) if s.kind is StopKind.INTERRUPT else None)
    t = guest("i=0; while [ $i -lt 20000 ]; do i=$((i+1)); done")
    time.sleep(0.2)
    dbg.interrupt()
    for _ in range(100):
        if ends and dbg.stop_info is None:
            break
        time.sleep(0.05)
    who.remove()
    t.join(60)
    rc, _ = agent.run("true")
    C.check("a listener steps and continues", ends == [StopKind.STEP] and rc == 0, ends)
    # an idle vCPU is halted, and may have no instruction to run
    time.sleep(0.5)
    dbg.interrupt()
    dbg.wait(30)
    try:
        got = dbg.step(timeout=2)
    except TimeoutError as e:
        got = str(e)
    held = dbg.stop_info
    dbg.cont()
    rc, _ = agent.run("true")
    C.check("after a step of an idle vCPU, stepped or not, the VM is stopped, and continues",
            held is not None and rc == 0, (got, held))
    print("idle step:", got, flush=True)
    C.check("removed listeners get nothing", len(seen) == 6 and dbg._events is None, len(seen))


def inspect(dbg, ksym):
    cpus = dbg.cpus()
    C.check("cpus()", [c.cpu_index for c in cpus] == list(range(opt.smp)), cpus)
    bp = dbg.breakpoint(ksym, kernel=True)
    t = guest()
    s = dbg.wait(30)
    groups = dbg.reg_groups()
    flat = {r.name: r for g in groups.values() for r in g}
    C.check("reg_groups(): the general registers are regs()",
            {r.name: r.value for r in groups["general"]} == dbg.regs(), groups["general"])
    C.check("reg_groups(): sizes and the pc", all(r.size == 8 for r in groups["general"]) and
            flat[PC].value == s.pc and flat[FLAGS].size == 4, groups["special"])
    same = []
    while len(same) < 40 or len(same) < 400 and len(set(same)) == 1:    # until they have changed
        same.append((dbg.reg(FLAGS) & 0xffffffff, gdb_flags(s.cpu) & 0xffffffff))
        dbg.step(3)
    C.check("the flags are the gdbstub's, stop after stop", all(x == y for x, y in same) and
            len(set(same)) > 1, (len(same), [(hex(x), hex(y)) for x, y in set(same)]))
    s = dbg.stop_info
    ins = dbg.insns(n=4, before=3)
    at = [i.addr for i in ins]
    C.check("insns(): in a row, with pc's after the three before it", at[3:4] == [s.pc] and
            all(x.addr + len(x.raw) == y.addr for x, y in zip(ins, ins[1:])) and len(ins) == 7, ins)
    C.check("disas() is insns() as text", dbg.disas(n=4) == [f"{i.addr:#x}: {i.text}" for i in ins[3:]],
            dbg.disas(n=4))

    # the view
    dbg.context_text()
    before = {r.name: r.value for g in ("general", "special") for r in dbg.reg_groups()[g]}
    dbg.step(3)
    after = {r.name: r.value for g in ("general", "special") for r in dbg.reg_groups()[g]}
    view = dbg.context_text()
    print(view, flush=True)
    C.check("the registers marked are those that changed", marked(view) ==
            {n for n in after if after[n] != before[n]} and PC in marked(view), marked(view))
    C.check("the sections, in order", re.findall(r"^--- (\w+) ", view, re.M) ==
            ["registers", "code", "stack"], view)
    C.check("the reason and the vCPU", view.startswith(f"vCPU {s.cpu.cpu_index} of {opt.smp} stopped "
            f"at {dbg.pc():#x}: step"), view.splitlines()[0])
    C.check("the current instruction is marked", [ln.split()[1] for ln in view.splitlines()
            if ln.startswith("=>")] == [f"{dbg.pc():#x}:"], view)
    sp = dbg.reg(SP)
    word = int.from_bytes(dbg.read(sp, 8), "little")
    C.check("the stack's first word", f"{sp:#x} +0x00: {word:#018x}" in view, view)
    C.check("chosen sections", "--- " not in dbg.context_text("stop") and
            re.findall(r"^--- (\w+) ", dbg.context_text("stack", "regs"), re.M) ==
            ["stack", "registers"], None)
    try:
        dbg.context_text("nonsense")
        C.check("an unknown section is refused", False, None)
    except ValueError as e:
        C.check("an unknown section is refused", "nonsense" in str(e), str(e))

    # where it goes
    f, tty = io.StringIO(), Terminal()
    dbg.context(file=f)
    C.check("a file gets plain text", f.getvalue() == view + "\n", f.getvalue())
    old = {k: os.environ.pop(k, None) for k in ("NO_COLOR", "COLUMNS", "TERM")}
    os.environ.update(COLUMNS="60", TERM="xterm")
    dbg.context(file=tty)
    got = tty.getvalue()
    C.check("a terminal gets colour, cut to its width", ESC.search(got) is not None and
            max(len(ln) for ln in ESC.sub("", got).splitlines()) <= 60, got)
    os.environ["NO_COLOR"] = "1"
    tty = Terminal()
    dbg.context(file=tty)
    C.check("NO_COLOR", ESC.search(tty.getvalue()) is None, tty.getvalue())
    for k, v in old.items():
        os.environ.pop(k, None)
        if v is not None:
            os.environ[k] = v
    for w in (1, 7, 30, 200):
        C.check(f"width {w}", max(len(ln) for ln in dbg.context_text(width=w).splitlines()) <= w, None)

    # what can't be read
    panda.arch.set_reg(s.cpu, SP, 0x10)
    bad = dbg.context_text("stack")
    panda.arch.set_reg(s.cpu, SP, sp)
    C.check("a stack that can't be read", bad.count("unreadable") == 8, bad)
    dbg.pc = lambda cpu=None: 0x10
    bad = dbg.context_text("code")
    del dbg.pc
    C.check("a pc that can't be read", "=> 0x10: unreadable" in bad, bad)
    if opt.smp > 1:
        other = next(c for c in cpus if c.cpu_index != s.cpu.cpu_index)
        v = dbg.context_text(cpu=other)
        C.check("another vCPU", f"showing vCPU {other.cpu_index} at {dbg.pc(other):#x}" in v, v)

    # the process, only with osi_isf
    C.check("nothing loads osi", "process" not in view.splitlines()[1] and
            "osi" not in panda.plugins and "osi_isf" not in panda.plugins, list(panda.plugins))
    ts = []
    for _ in range(50):
        t0 = time.perf_counter()
        dbg.context_text(color=True, width=120)
        ts.append(time.perf_counter() - t0)
    print("PYDBG-TIMING " + json.dumps({f"context_ms_{k}": round(v * 1e3, 4) for k, v in
                                       (("min", min(ts)), ("median", sorted(ts)[25]), ("max", max(ts)))}), flush=True)
    bp.delete()
    dbg.cont()
    t.join(60)
    panda.load_plugin("osi", {"disable-autoload": "true"})
    panda.load_plugin("osi_isf", {"isf": isf})
    names = []

    def in_dd(cpu):
        names.append(dbg.proc(cpu))
        return names[-1] == "dd"
    bp = dbg.breakpoint(ksym, cond=in_dd, kernel=True)
    t = guest("dd if=/proc/version of=/dev/null bs=1 count=16")
    dbg.wait(30)
    v = dbg.context_text()
    C.check("the process, with osi_isf", re.search(r"^process dd \(pid \d+\)$", v, re.M), (names, v))
    if opt.sample:
        dbg.step(12)
        for name, args in (("txt", {}), ("ansi", dict(color=True, width=100))):
            with open(f"{opt.sample}.{name}", "w") as out:
                out.write(dbg.context_text(**args) + "\n")
    bp.delete()
    dbg.cont()
    t.join(60)


class Script:
    """A stdin of lines; a callable runs when the prompt asks for a line, and gives none."""

    def __init__(self, steps):
        self.steps = iter(steps)

    def readline(self):
        for s in self.steps:
            if not callable(s):
                return s + "\n"
            s()
        return ""


def repl(dbg, ksym):
    sys.modules["IPython"] = sys.modules["IPython.terminal.embed"] = None   # the plain console
    n = 1 + max([b.id for b in dbg.breakpoints], default=0)
    marks, late, threads = {}, {}, []
    out = io.StringIO()

    def mark(name):
        return lambda: marks.__setitem__(name, len(out.getvalue()))

    def run():
        threads.append(guest())

    def busy():
        threads[0].join(60)
        threads.append(guest("i=0; while [ $i -lt 20000 ]; do i=$((i+1)); done"))
        time.sleep(0.2)

    def interrupt():
        dbg.interrupt()
        for _ in range(200):
            if "stopped at" in out.getvalue()[marks["late"]:]:
                break
            time.sleep(0.05)
        late["seen"] = out.getvalue()[marks["late"]:]
    dbg.interrupt()
    dbg.wait(30)
    stdin, stdout = sys.stdin, sys.stdout
    sys.stdout, sys.stdin = out, Script([
        mark("si"), "si 2", mark("py"), "print('py', stop.reason, hex(stop.pc))",
        mark("b"), f"b {ksym:#x}", run, mark("c"), "c", mark("go"), "delete", "dbg.cont()", busy, mark("late"),
        interrupt, mark("off"), "ctx off", "si", mark("ctx"), "ctx stack", "p nonsense", "dbg.cont()"])
    try:
        dbg.repl()
    finally:
        sys.stdin, sys.stdout = stdin, stdout
    names = list(marks)
    text = out.getvalue()
    part = {a: text[marks[a]:marks[b] if b else None] for a, b in zip(names, names[1:] + [None])}
    C.check("repl: the view at the start", text.count("--- registers", 0, marks["si"]) == 1 and
            ": interrupt" in text[:marks["si"]], text[:marks["si"]])
    C.check("repl: si shows the view once, no other line", part["si"].count("stopped at") == 1 and
            part["si"].count("--- stack") == 1, part["si"])
    C.check("repl: Python sees the new stop, and shows nothing", re.search(r"py step 0x", part["py"]) and
            "stopped at" not in part["py"], part["py"])
    C.check("repl: b", re.search(r"breakpoint \d+ at", part["b"]), part["b"])
    C.check("repl: c shows the breakpoint", part["c"].count("stopped at") == 1 and
            re.search(rf"at {ksym:#x}: breakpoint \d+ \(hit 1 time\)", part["c"]), part["c"])
    C.check("repl: a stop that comes while the prompt waits", late["seen"].count("--- stack") == 1,
            late["seen"])
    C.check("repl: ctx off", "context at each stop: off" in part["off"] and
            "--- " not in part["off"] and part["off"].count("stopped at") == 1, part["off"])
    C.check("repl: ctx SECTION, and an error is a line", part["ctx"].count("--- stack") == 1 and
            "NameError" in part["ctx"] and "--- code" not in part["ctx"], part["ctx"])
    C.check("repl: the listener is gone after it", dbg._listeners == [] and n > 0, dbg._listeners)
    dbg.context_on_stop = True
    for t in threads:
        t.join(60)
    C.check("repl: the guest runs on", not any(t.is_alive() for t in threads), threads)


@panda.queue_blocking
def drive():
    try:
        m.revert(panda, agent)
        _, o = agent.run(f"grep ' {KSYM}$' /proc/kallsyms")
        ksym = int(o.split()[0], 16)
        for part in (stops, inspect, repl):
            part(panda.dbg, ksym)
        rc, o = agent.run("echo alive")
        C.check("the guest is alive at the end", rc == 0 and b"alive" in o, o)
    except Exception:
        import traceback
        C.check("no exception", False, traceback.format_exc())
    finally:
        panda.end_analysis()


panda.run()
sys.exit(C.report(f"PYDBG_CONTEXT {arch}"))
