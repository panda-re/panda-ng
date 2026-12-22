"""panda.dbg.next() and finish(): step over and step out.

Run: panda-python tests/pydbg_over.py <dir>/busybox-<arch>.json [--smp N] [--intel]
(an image from tests/mkbusybox.py; the machine is tests/testmachine.py's)

tests/programs/stepover_<arch>.S runs as two processes with the same code and stack addresses:
- next() from the start of work() to its end stops at each of its instructions in turn, in the
  same process at the same stack pointer: over a recursive call, system calls that switch to the
  other process, writes that fault, an x86 rep, tail calls and jumps made with ret;
- finish() from the third level of a recursion, from its first instruction and from later ones,
  goes up one level; from a function that ends in a tail call or a retpoline, to the caller;
- a function that does not return: a breakpoint in it, interrupt() and the timeout end next() and
  finish(), with the VM stopped, and nothing is left behind;
- listeners get one event each way;
- with arguments it runs two processes of two threads each, which move from vCPU to vCPU: next()
  and finish() follow the thread, in user mode and in the kernel, and not the child of a vfork,
  another thread, another process or another level of a recursion;
- step(), next() and finish() that arrive at a breakpoint hit it: the stop is the breakpoint's, it
  counts once, its condition is tested once, step(n) ends there, and what comes next leaves without
  a second report, also from an instruction that faults and from an x86 rep; other hooks at the
  address run as often as without a debugger;
- in the kernel's read entry: finish() goes to the return address the vCPU had at the entry,
  next() stays in the function until it returns;
- the prompt's ni and finish.
"""
import argparse
import sys
import threading
import time

from testlib import Checks
from testmachine import Agent, Machine

PANDA_TEST = dict(area="debugger", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64"], plugins=["hooks"],
                  variants=dict(smp=[1, 4]), timeout=600)

from stepover_programs import PROGRAMS  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
ap.add_argument("--intel", action="store_true", help="x86_64: an Intel CPU, whose kernel has KPTI")
opt = ap.parse_args()
m = Machine(opt.image, smp=opt.smp, intel=opt.intel)
arch = m.arch
KSYM = {"x86_64": "__x64_sys_read", "aarch64": "__arm64_sys_read"}[arch]
SP, WHO, ARG = {"x86_64": ("RSP", "R15", "RDI"), "aarch64": ("SP", "X28", "X0")}[arch]
panda = m.panda()
agent = Agent(panda)
C = Checks(arch)


def elf():
    import base64
    return base64.b64decode(PROGRAMS[arch])


NAMES = ("work work_end fact fact_ret tail tail_ret thunked thunked_ret spin spin_ret flag leaf "
         "mwork hop hop_in hop_ret vf_ret mwork_end").split()
at = elf().index(b"STEPOVER") + 8
L = {n: int.from_bytes(elf()[at + 8 * i:at + 8 * i + 8], "little") for i, n in enumerate(NAMES)}


def returns_to(dbg):
    """Where the function that the vCPU is at the first instruction of returns to."""
    if arch == "x86_64":
        return int.from_bytes(dbg.read(dbg.reg(SP), 8), "little")
    return dbg.reg("LR")


def user(dbg):
    from pandare2.dbg import StopKind

    def parent(cpu):
        return dbg.reg(WHO, cpu) == 1

    def at(name, cond=parent):
        bp = dbg.breakpoint(L[name], cond=cond, kernel=False)
        if dbg.stop_info:
            dbg.cont()
        s = dbg.wait(30)
        bp.delete()
        return s
    agent.put("/tmp/stepover", elf())
    agent.run("/tmp/stepover >/dev/null 2>&1 & sleep 0.3")

    s = at("work")
    C.check("stopped in work()", s is not None and s.pc == L["work"], s)
    if s is None:
        return
    want = []
    for i in dbg.insns(L["work"], 60):
        if i.addr > L["work_end"]:
            break
        want.append(i.addr)
    for turn in range(3):
        sp, asid, got, bad = dbg.reg(SP), panda.current_asid(dbg.cpu), [dbg.pc()], []
        t0 = time.perf_counter()
        while got[-1] != L["work_end"] and len(got) < len(want) + 5:
            s = dbg.next(timeout=30)
            got.append(s.pc)
            if s.kind is not StopKind.STEP or s.cpu != dbg.cpu or not parent(s.cpu) or \
                    panda.current_asid(s.cpu) != asid or abs(dbg.reg(SP) - sp) > 16:
                bad.append((hex(s.pc), s, hex(dbg.reg(SP))))
        ms = (time.perf_counter() - t0) / len(got) * 1e3
        C.check(f"next() goes through work() in a line, in one process ({turn})", got == want and
                not bad, ([hex(p) for p in got], [hex(p) for p in want], bad))
        s = at("work")
    print(f"PYDBG-TIMING next_ms={ms:.3f}", flush=True)

    # out of a recursion: the arguments are 5 4 3 2 1 0 on the way down
    depth = 16      # the stack each level takes
    for steps in (0, 1, 2, 3):
        s = at("fact", lambda cpu: parent(cpu) and dbg.reg(ARG, cpu) == 3)
        sp = dbg.reg(SP)
        if steps:
            dbg.step(steps)
        ups = []
        for _ in range(3):
            s = dbg.finish(timeout=60)
            ups.append((s.pc, dbg.reg(SP) - sp, s.kind, parent(s.cpu)))
        up = 8 if arch == "x86_64" else 0
        C.check(f"finish() goes up one level of a recursion each time, {steps} instructions in",
                ups[:2] == [(L["fact_ret"], up + i * depth, StopKind.STEP, True) for i in range(2)] and
                L["work"] < ups[2][0] < L["work_end"],
                [(hex(a), *b) for a, *b in ups])
    for name in ("tail", "thunked", "leaf"):
        s = at(name)
        sp = dbg.reg(SP)
        s = dbg.finish(timeout=30)
        C.check(f"finish() from {name}()", s.pc in ({L[f"{name}_ret"]} if name != "leaf" else
                {L["tail_ret"], L["thunked_ret"]}) and dbg.reg(SP) == sp + (arch == "x86_64") * 8 and
                parent(s.cpu), (hex(s.pc), hex(dbg.reg(SP)), hex(sp)))

    # a function that doesn't come back
    def spin():
        at("thunked_ret")
        dbg.write(L["flag"], b"\1")

    def spinning():
        """An interrupt's stop can be in a handler, or another process: back to the parent's spin()."""
        if not (parent(dbg.cpu) and L["spin"] <= dbg.pc() < L["flag"]):
            at("spin")

    def release():
        spinning()
        dbg.write(L["flag"], b"\0")
    events = []
    spin()
    who = dbg.listen(stopped=lambda s: events.append(s.kind), continued=events.append)
    threading.Timer(0.5, dbg.interrupt).start()
    s = dbg.next(timeout=30)
    C.check("interrupt() ends next()", s.kind is StopKind.INTERRUPT and s is dbg.stop_info, s)
    threading.Timer(0.5, dbg.interrupt).start()
    spinning()
    s = dbg.finish(timeout=30)
    C.check("interrupt() ends finish()", s.kind is StopKind.INTERRUPT, s)
    time.sleep(0.3)
    who.remove()
    # finish() lets every vCPU run now and then: an interrupt() can come just as that ends
    ends = []
    for i in range(60):
        spinning()
        timer = threading.Timer(0.02 + 0.001 * i, dbg.interrupt)
        timer.start()
        try:
            ends.append(dbg.finish(timeout=3).kind)
        except TimeoutError:
            ends.append("lost")
        timer.join()
    C.check("interrupt() is never lost in finish()", ends == [StopKind.INTERRUPT] * 60,
            (ends.count("lost"), set(ends)))
    C.check("one event each way", events[:2] == [None, StopKind.INTERRUPT] and
            events[-2:] == [None, StopKind.INTERRUPT], events)
    release()
    spin()
    bp = dbg.breakpoint(L["spin"], cond=parent, kernel=False)
    s = dbg.next(timeout=30)
    C.check("a breakpoint in the function ends next()", s.kind is StopKind.BREAKPOINT and
            s.reason is bp and s.hit_ids == (bp.id,) and s.pc == L["spin"], (s, s.kind))
    bp.delete()
    for fn in (dbg.next, dbg.finish):
        t0 = time.monotonic()
        try:
            if fn == dbg.next:
                release()
                spin()
            got = fn(timeout=1)
        except TimeoutError as e:
            got = str(e)
        C.check(f"the timeout ends {fn.__name__}()", isinstance(got, str) and dbg.stop_info is not None
                and time.monotonic() - t0 < 10, (got, dbg.stop_info))
        spinning()
    release()
    s = at("thunked_ret")
    s = dbg.next(timeout=30)
    C.check("next() again, after those", s.pc == L["spin_ret"] and s.kind is StopKind.STEP, s)
    # a breakpoint where next() ends is reported as itself
    at("thunked_ret")
    bp = dbg.breakpoint(L["spin_ret"], cond=parent, kernel=False)
    s = dbg.next(timeout=30)
    C.check("a breakpoint where next() ends", s.kind is StopKind.BREAKPOINT and s.hit_ids == (bp.id,), s)
    bp.delete()
    at("thunked_ret")
    r = dbg.cmd("ni")
    C.check("ni", f"at {L['spin_ret']:#x}: step" in r, r)
    at("tail")
    r = dbg.cmd("finish")
    C.check("finish at the prompt", f"at {L['tail_ret']:#x}: step" in r, r)
    C.check("no breakpoints left", dbg.breakpoints == [], dbg.breakpoints)
    dbg.cont()
    rc, o = agent.run("killall stepover")
    C.check("the guest runs on", rc == 0, o)


def nothing_ran(dbg):
    """Steps that the VM stops before their instruction are taken again."""
    from pandare2.dbg import RUN_STATE_DEBUG, StopKind
    agent.run("/tmp/stepover >/dev/null 2>&1 & sleep 0.3")
    bp = dbg.breakpoint(L["work"], cond=lambda c: dbg.reg(WHO, c) == 1, kernel=False)
    dbg.wait(30)
    plain, cut = dbg._step_cpu, []

    def step_cpu(cpu):          # main loop thread: the vCPU has not run when the stop comes
        plain(cpu)
        if len(cut) % 2 == 0:
            panda.libpanda.panda_stop(RUN_STATE_DEBUG)
        cut.append(1)
    dbg._step_cpu = step_cpu
    try:
        first = [i.addr for i in dbg.insns(n=2)]
        other = dbg.breakpoint(first[1], kernel=False)
        s1, s2 = dbg.step(), dbg.step()
    finally:
        dbg._step_cpu = plain
    C.check("a step that ran nothing is taken again", s1.pc == first[1] and
            s2.kind is StopKind.STEP and s2.pc != first[1], (list(map(hex, first)), s1, s2))
    C.check("so is one onto a breakpoint", s1.kind is StopKind.BREAKPOINT and other.hits == 1 and
            bp.hits == 1, (s1.kind, other, bp))
    bp.delete()
    other.delete()
    dbg.cont()
    agent.run("killall stepover")


def moving(dbg, ksym):
    """Threads that go from vCPU to vCPU (mwork)."""
    from pandare2.dbg import StopKind
    agent.run(f"/tmp/stepover {' '.join(['x'] * opt.smp)} >/dev/null 2>&1 & sleep 0.3")
    ret = {"x86_64": "RAX", "aarch64": "X0"}[arch]

    def me(cpu):
        return dbg.reg(WHO, cpu) == 1

    def at(addr, cond=me, **where):
        bp = dbg.breakpoint(addr, cond=cond, **(where or {"kernel": False}))
        if dbg.stop_info:
            dbg.cont()
        s = dbg.wait(30)
        bp.delete()
        return s
    moved, wrong = 0, []
    for turn in range(10):
        s = at(L["mwork"])
        if s is None:
            C.check("stopped in mwork()", False, turn)
            return
        want = [i.addr for i in dbg.insns(L["mwork"], 20) if i.addr <= L["mwork_end"]]
        sp, asid, got = dbg.reg(SP), panda.current_asid(dbg.cpu), [dbg.pc()]
        while got[-1] != L["mwork_end"] and len(got) < len(want) + 3:
            cpu = dbg.cpu
            try:
                s = dbg.next(timeout=10)
            except TimeoutError as e:
                wrong.append((turn, hex(got[-1]), str(e)))
                break
            got.append(s.pc)
            moved += s.cpu != cpu
            if s.kind is not StopKind.STEP or not me(s.cpu) or s.cpu != dbg.cpu or s.pc != dbg.pc() or \
                    panda.current_asid(s.cpu) != asid or abs(dbg.reg(SP) - sp) > 16 or \
                    s.pc == L["vf_ret"] and dbg.reg(ret) == 0:
                wrong.append((turn, s, hex(dbg.reg(SP)), hex(sp), dbg.reg(ret)))
        if got != want:
            wrong.append((turn, [hex(p) for p in got], [hex(p) for p in want]))
    C.check("next() follows its thread to other vCPUs, and no other", not wrong and
            (moved >= 5 or opt.smp == 1), (moved, wrong[:4]))
    moved, wrong = 0, []
    for turn in range(10):
        # the first hop() of a round, or the second or third level of its recursion
        level = turn % 3
        at(L["hop"], lambda cpu: me(cpu) and dbg.reg(ARG, cpu) & 0xffffffff == 2 - level)
        sp, cpu = dbg.reg(SP), dbg.cpu
        if turn % 2:
            dbg.next(timeout=10)
        try:
            s = dbg.finish(timeout=20)
        except TimeoutError as e:
            wrong.append((turn, str(e)))
            continue
        moved += s.cpu != cpu
        if s.pc != (L["hop_in"] if level else L["hop_ret"]) or s.kind is not StopKind.STEP or \
                not me(s.cpu) or dbg.reg(SP) != sp + (arch == "x86_64") * 8:
            wrong.append((turn, s, hex(dbg.reg(SP)), hex(sp)))
    C.check("finish() follows its thread to other vCPUs", not wrong and (moved >= 5 or opt.smp == 1),
            (moved, wrong[:4]))
    # in the kernel: out of the system call's function, which moves the thread itself
    moved, wrong = 0, []
    for turn in range(6):
        at(ksym, lambda cpu: True, kernel=True)
        to, sp, cpu = returns_to(dbg), dbg.reg(SP), dbg.cpu
        try:
            s = dbg.finish(timeout=60)
        except TimeoutError as e:
            wrong.append((turn, str(e)))
            continue
        moved += s.cpu != cpu
        if s.pc != to or s.kind is not StopKind.STEP or dbg.reg(SP) != sp + (arch == "x86_64") * 8:
            wrong.append((turn, s, hex(to), hex(dbg.reg(SP)), hex(sp)))
    C.check("finish() in the kernel follows its thread", not wrong and (moved or opt.smp == 1),
            (moved, wrong[:4]))
    dbg.cont()
    rc, o = agent.run("killall stepover")
    C.check("the guest runs on after the moving threads", rc == 0, o)


def arriving(dbg):
    """Steps that arrive at a breakpoint."""
    from pandare2.dbg import StopKind

    def parent(cpu):
        return dbg.reg(WHO, cpu) == 1

    def at(name):
        bp = dbg.breakpoint(L[name], cond=parent, kernel=False)
        if dbg.stop_info:
            dbg.cont()
        s = dbg.wait(30)
        bp.delete()
        return s
    agent.run("/tmp/stepover >/dev/null 2>&1 & sleep 0.3")
    at("work")
    line = [i.addr for i in dbg.insns(L["work"], 60) if i.addr <= L["work_end"]]
    runs = dict.fromkeys(line, 0)

    def count(a):
        def fn(cpu, tb, h):
            runs[a] += parent(cpu)
        return fn
    others = [panda.hook(a, kernel=False)(count(a)) for a in line]
    # how often each runs in a round without a debugger: more than once where it faults
    at("work_end")
    runs.update(dict.fromkeys(line, 0))
    at("work_end")
    plain = dict(runs)

    # a breakpoint on every instruction of work(): next() hits each once
    at("work")
    runs.update(dict.fromkeys(line, 0))
    tested = dict.fromkeys(line, 0)

    def cond(a):
        def fn(cpu):
            tested[a] += parent(cpu)
            return parent(cpu)
        return fn
    bps = {a: dbg.breakpoint(a, cond=cond(a), kernel=False) for a in line[1:]}
    wrong = []
    for a in line[1:]:
        s = dbg.next(timeout=30)
        if s.pc != a or s.kind is not StopKind.BREAKPOINT or s.reason is not bps.get(s.pc) or \
                s.hit_ids != (bps[a].id,) or bps[a].hits != 1 or s is not dbg.stop_info:
            wrong.append((hex(a), s, s.kind, bps[a]))
            break
    C.check("next() onto a breakpoint is its hit, once", not wrong, wrong)
    C.check("the condition is tested once", wrong or [tested[a] for a in line[1:]] == [1] * len(bps), tested)
    for b in bps.values():
        b.delete()
    dbg.next(timeout=30)
    # single steps go through a rep a round at a time; every other instruction runs as in plain
    odd = {hex(a): (runs[a], plain[a]) for a in line[1:] if runs[a] != plain[a]}
    reps = {hex(i.addr) for i in dbg.insns(L["work"], 60) if i.text.startswith("rep")}
    C.check("other hooks run once each time an instruction does", wrong or set(odd) <= reps, odd)
    for h in others:
        h.delete()

    # cont() from each of them: the next stop is another one
    at("work")
    bps = {a: dbg.breakpoint(a, cond=parent, kernel=False) for a in line}
    got = []
    dbg.next(timeout=30)
    for i in range(len(line) - 1):
        got.append(dbg.pc())
        dbg.cont()
        dbg.wait(30)
    C.check("cont() leaves a breakpoint that a step arrived at", got == line[1:],
            ([hex(p) for p in got], [hex(p) for p in line[1:]]))
    for b in bps.values():
        b.delete()

    # step(): into a function, in a step(n), and a condition that does not hold
    at("work")
    bp = dbg.breakpoint(L["fact"], cond=parent, kernel=False)
    s = dbg.step(20)
    C.check("step(n) ends at a breakpoint", s.pc == L["fact"] and s.kind is StopKind.BREAKPOINT and
            s.reason is bp and bp.hits == 1, (s, bp))
    s = dbg.step()
    C.check("step() leaves it", s.pc != L["fact"] and s.kind is StopKind.STEP and bp.hits == 1, (s, bp))
    bp.delete()
    asked = []
    at("work")
    bp = dbg.breakpoint(L["fact"], cond=lambda cpu: asked.append(parent(cpu)), kernel=False)
    own = [dbg.breakpoint(L["fact"], kernel=True), dbg.breakpoint(L["fact"], asid=1)]
    for _ in range(20):
        s = dbg.step()
        if s.pc == L["fact"]:
            break
    t = dbg.step()
    C.check("a condition that does not hold, and filters, leave it a step", s.kind is StopKind.STEP and
            t.kind is StopKind.STEP and t.pc != s.pc and asked.count(True) == 1 and
            not any(b.hits for b in (bp, *own)), (s, t, asked, bp, own))
    for b in (bp, *own):
        b.delete()
    # finish() to a breakpoint, and through one in the function
    at("tail")
    bp = [dbg.breakpoint(L[n], cond=parent, kernel=False) for n in ("leaf", "tail_ret")]
    got = [dbg.finish(timeout=30) for _ in range(2)]
    C.check("finish() onto breakpoints", [(s.pc, s.reason, s.kind) for s in got] ==
            [(b.addr, b, StopKind.BREAKPOINT) for b in bp] and [b.hits for b in bp] == [1, 1], (got, bp))
    r = dbg.cmd("si")
    C.check("si leaves it", ": step" in r and bp[1].hits == 1, r)
    for b in bp:
        b.delete()
    # two breakpoints, and a script's stop, at one address
    at("tail")
    first = dbg.insns(n=2)[1].addr
    bp = [dbg.breakpoint(first, cond=parent, kernel=False) for _ in range(2)]
    s = dbg.step()
    C.check("two breakpoints at one address", set(s.hit_ids) == {b.id for b in bp} and
            [b.hits for b in bp] == [1, 1], (s, s.hit_ids))
    for b in bp:
        b.delete()
    dbg.cont()
    rc, o = agent.run("killall stepover")
    C.check("the guest runs on after the breakpoints", rc == 0 and dbg.breakpoints == [], o)


def kernel(dbg, ksym):
    from pandare2.dbg import StopKind
    for steps in (0, 1, 12):
        bp = dbg.breakpoint(ksym, kernel=True)
        t = threading.Thread(target=agent.run, args=("cat /proc/version",), daemon=True)
        t.start()
        dbg.wait(30)
        bp.delete()
        to, sp = returns_to(dbg), dbg.reg(SP)
        if steps:
            dbg.step(steps)
        t0 = time.perf_counter()
        s = dbg.finish(timeout=60)
        print(f"PYDBG-TIMING finish_ms={(time.perf_counter() - t0) * 1e3:.1f}", flush=True)
        C.check(f"finish() in the kernel, {steps} instructions in", s.pc == to and
                s.kind is StopKind.STEP and dbg.reg(SP) == sp + (arch == "x86_64") * 8,
                (hex(s.pc), hex(to), s.kind))
        dbg.cont()
        t.join(60)
    _, o = agent.run("cut -d' ' -f1 /proc/kallsyms | sort -u")
    end = min(a for a in (int(x, 16) for x in o.split()) if a > ksym)
    bp = dbg.breakpoint(ksym, kernel=True)
    t = threading.Thread(target=agent.run, args=("cat /proc/version",), daemon=True)
    t.start()
    dbg.wait(30)
    bp.delete()
    to, pcs = returns_to(dbg), []
    while len(pcs) < 500:
        s = dbg.next(timeout=30)
        if s.pc == to or s.kind is not StopKind.STEP:
            break
        pcs.append(s.pc)
    inside = [p for p in pcs if ksym <= p < end]
    # a tail call or a return thunk is the only way out of it
    C.check("next() in the kernel stays in the function, then returns", s.pc == to and inside and
            pcs[:len(inside)] == inside, (hex(ksym), hex(end), [hex(p) for p in pcs], s))
    dbg.cont()
    t.join(60)
    C.check("the command finishes", not t.is_alive())


@panda.queue_blocking
def drive():
    try:
        m.revert(panda, agent)
        _, o = agent.run(f"grep ' {KSYM}$' /proc/kallsyms")
        _, mover = agent.run(f"grep ' {KSYM.replace('read', 'sched_setaffinity')}$' /proc/kallsyms")
        for part, args in ((user, ()), (arriving, ()), (nothing_ran, ()),
                           (moving, (int(mover.split()[0], 16),)), (kernel, (int(o.split()[0], 16),))):
            t0 = time.monotonic()
            part(panda.dbg, *args)
            print(f"{part.__name__}: {time.monotonic() - t0:.1f} s", flush=True)
        rc, o = agent.run("echo alive")
        C.check("the guest is alive at the end", rc == 0 and b"alive" in o, o)
    except Exception:
        import traceback
        C.check("no exception", False, traceback.format_exc())
    finally:
        panda.end_analysis()


panda.run()
sys.exit(C.report(f"PYDBG_OVER {arch}"))
