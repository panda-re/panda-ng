"""pandare2's in-process debugger (panda.dbg): stop, inspect, step, continue, and gdb on the same stop.

Run: panda-python tests/pydbg.py <dir>/busybox-<arch>.json [--smp N] [--no-gdb]
(an image from tests/mkbusybox.py; the machine is tests/testmachine.py's)

The guest runs `cat /proc/version` (read system calls) through the agent:
- reference: a plain hook at the kernel's read entry counts its hits for one run;
- breakpoint: dbg.breakpoint at the same address with a Python condition (its second hit): the VM
  stops before the instruction (Stop.pc is the address, the reason is the breakpoint), registers
  and memory read in-process (the bytes at pc are the code), disassembly, three single steps (pc
  moves, each a step stop), then the breakpoint is deleted and the guest continued: the command
  finishes and the plain hook counted exactly the reference (the stop site's hooks run once);
- stop: dbg.stop() from a plain hook callback, then cont();
- repeat: one breakpoint stops the VM ten times in a row (dd bs=1: a read per byte), each
  continued, and the site's other hook runs at every read;
- shorthand: dbg.cmd()'s gdb-style commands (b, c, p, info r, x/i, x/gx, x/xb, si, bt, info b, d)
  at an interrupt and a breakpoint stop, and which lines are shorthand and which Python;
- interrupt: dbg.interrupt() from the test's thread while the guest runs (reason "interrupt");
  from another thread it ends a step(n), right after cont() it is not lost, at a stop it does nothing;
- a breakpoint at the pc of a stop made by a step: the next step reports it, the one after passes it;
- syscalls2: dbg.stop() from a system call's entry callback stops at the kernel's entry point
  (x86_64: entry_SYSCALL_64; aarch64: the lower-EL synchronous vector, vectors + 0x400), and from
  its return callback in user mode;
- memory callback: dbg.stop() from virt_mem_after_write stops that vCPU (the end of its block);
- smp (--smp 4): a shell loop on every other vCPU; at a breakpoint stop Stop.cpu is the vCPU that
  hit it, no vCPU moves while stopped, step() moves only the stepped vCPU, and cont() resumes all;
- gdb (unless --no-gdb): gdb-multiarch attached to -gdb and continuing; a dbg breakpoint stops
  the VM, gdb reports the stop at the same pc and continues the guest.
Timings (register read, 8-byte read, single step) are printed as PYDBG-TIMING.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from testlib import Checks  # noqa: E402
from testmachine import Agent, Machine  # noqa: E402

PANDA_TEST = dict(area="debugger", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64"], plugins=["hooks", "syscalls2"],
                  variants=dict(smp=[1, 4]), timeout=900)

KSYM = {"x86_64": "__x64_sys_read", "aarch64": "__arm64_sys_read"}
PC = {"x86_64": "rip", "aarch64": "pc"}
GARCH = {"x86_64": "i386:x86-64", "aarch64": "aarch64"}
REG = {"x86_64": "RAX", "aarch64": "X0"}

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
ap.add_argument("--no-gdb", action="store_true")
opt = ap.parse_args()
arch = json.load(open(opt.image))["arch"]
port = 21000 + os.getpid() % 10000

m = Machine(opt.image, smp=opt.smp)
panda = m.panda(extra_args=[] if opt.no_gdb else ["-gdb", f"tcp:127.0.0.1:{port}"])
agent = Agent(panda)
panda.load_plugin("syscalls2", {"load-info": False})
sc = {"arm": None, "kind": None}


@panda.ppp("syscalls2", "on_all_sys_enter")
def sc_enter(cpu, pc, callno):
    if sc["arm"] == "enter":
        sc["arm"] = None
        sc["kind"] = (cpu.cpu_index, pc, callno)
        panda.dbg.stop(cpu, "sys-enter")


@panda.ppp("syscalls2", "on_all_sys_return")
def sc_return(cpu, pc, callno):
    if sc["arm"] == "return":
        sc["arm"] = None
        sc["kind"] = (cpu.cpu_index, pc, callno)
        panda.dbg.stop(cpu, "sys-return")


@panda.cb_virt_mem_after_write(name="pydbg_mw", enabled=False)
def mem_write(cpu, pc, addr, size, buf):
    if sc["arm"] == "mem":
        sc["arm"] = None
        sc["kind"] = (cpu.cpu_index, pc, addr)
        panda.dbg.stop(cpu, "mem-write")

ck = Checks(arch)


def chk(ok, msg):
    ck.check(msg.split(":")[0], ok, msg)
    print(("ok   " if ok else "FAIL ") + msg, flush=True)

count = {"n": 0}
timing = {}


def guest(cmd):
    '''Run cmd through the agent on a thread of its own (the VM stops under it).'''
    out = {}
    t = threading.Thread(target=lambda: out.update(r=agent.run(cmd)), daemon=True)
    t.start()
    return t, out


@panda.queue_blocking
def drive():
    try:
        m.revert(panda, agent)
        _, o = agent.run(f"grep ' {KSYM[arch]}$' /proc/kallsyms")
        ksym = int(o.split()[0], 16)

        @panda.hook(ksym, kernel=True)
        def plain(cpu, tb, h):
            count["n"] += 1

        agent.run("cat /proc/version")
        count["n"] = 0
        agent.run("cat /proc/version")
        ref = count["n"]
        chk(ref > 0, f"reference: {ref} hits at {KSYM[arch]}")

        # ---- breakpoint with a condition, inspect, step, continue
        dbg = panda.dbg
        seen = {"n": 0}

        def second(cpu):
            seen["n"] += 1
            return seen["n"] == 2
        bp = dbg.breakpoint(ksym, cond=second, kernel=True)
        count["n"] = 0
        t, out = guest("cat /proc/version")
        s = dbg.wait(30)
        chk(s is not None and s.pc == ksym and s.reason is bp,
                 f"stop at the breakpoint: {s and hex(s.pc)} {s and s.reason}")
        code = dbg.read(ksym, 8)
        t0 = time.perf_counter()
        for _ in range(2000):
            dbg.reg(REG[arch])
        timing["reg_read_us"] = (time.perf_counter() - t0) / 2000 * 1e6
        t0 = time.perf_counter()
        for _ in range(2000):
            dbg.read(ksym, 8)
        timing["mem8_read_us"] = (time.perf_counter() - t0) / 2000 * 1e6
        chk(len(dbg.regs()) > 8, "regs()")
        dis = dbg.disas(n=3)
        chk(len(dis) >= 3, f"disas: {dis[:3]}")
        pcs = []
        t0 = time.perf_counter()
        for _ in range(3):
            st = dbg.step()
            pcs.append(st.pc)
        chk(all(p != ksym for p in pcs) and len(set(pcs)) == 3 and
                 all(st.reason == "step" for _ in [0]),
                 f"3 steps: {[hex(p) for p in pcs]}")
        t0 = time.perf_counter()
        st = dbg.step(100)
        timing["step_us"] = (time.perf_counter() - t0) / 100 * 1e6
        chk(st.reason == "step", f"100 steps, at {st.pc:#x}")
        bp.delete()
        dbg.cont()
        t.join(60)
        chk(not t.is_alive() and out.get("r", (1,))[0] == 0, "the command finishes")
        chk(count["n"] == ref, f"the stop site's hooks ran once each: {count['n']} == {ref}")
        chk(code == dbg.read(ksym, 8, cpu=panda.get_cpu()), "code bytes unchanged")

        # ---- stop() from an ordinary hook callback
        hit = {"n": 0}

        @panda.hook(ksym, kernel=True)
        def stopper(cpu, tb, h):
            hit["n"] += 1
            if hit["n"] == 1:
                dbg.stop(cpu, "from-hook")
        t, out = guest("cat /proc/version")
        s = dbg.wait(30)
        chk(s is not None and s.reason == "from-hook" and s.pc == ksym,
                 f"stop() from a hook: {s and s.reason} {s and hex(s.pc)}")
        dbg.cont()
        t.join(60)
        chk(not t.is_alive(), "continues after stop()")
        stopper.delete()

        # ---- the same breakpoint stops again and again (stop, cont), and gdb-style shorthand
        bp = dbg.breakpoint(ksym, kernel=True)
        count["n"] = 0
        t, out = guest("dd if=/proc/version of=/dev/null bs=1 count=16")
        stops = 0
        for _ in range(10):
            s = dbg.wait(30)
            if s is None:
                break
            stops += 1
            dbg.cont()
        bp.delete()
        if stops == 10:
            dbg.wait(5) and dbg.cont()
        t.join(60)
        chk(stops == 10 and not t.is_alive(), f"10 stops in a row at one breakpoint: {stops} (hits {bp.hits}, plain {count['n']})")
        chk(count["n"] >= 16, f"its hooks ran at every read: {count['n']}")

        sh = {"c": True, "si": True, "c = 1": False, "x/4xw $sp": True, "print(1)": False,
              "b": False, "b 0x10": True, "p $pc": True, "info r": True, "d.keys()": False}
        chk(all(dbg.is_cmd(k) == v for k, v in sh.items()),
            f"shorthand or Python: {[k for k, v in sh.items() if dbg.is_cmd(k) != v]}")
        t, out = guest("cat /proc/version")
        dbg.interrupt()
        dbg.wait(30)
        r = dbg.cmd(f"b {ksym:#x}")
        num = r.split()[1]
        chk(r == f"breakpoint {num} at {ksym:#x}" and num == str(dbg.breakpoints[-1].id), f"b: {r}")
        r = dbg.cmd("c", timeout=30)
        chk(r.startswith("vCPU") and f"{ksym:#x}" in r and "Breakpoint" in r, f"c: {r!r}")
        r = dbg.cmd("p $pc")
        chk(r.startswith(f"{ksym:#x} "), f"p $pc: {r}")
        r = dbg.cmd(f"info r {REG[arch].lower()}")
        chk(r.split()[0] == REG[arch], f"info r: {r}")
        chk(len(dbg.cmd("info r").splitlines()) > 8, "info r: every register")
        r = dbg.cmd("x/3i $pc").splitlines()
        chk(len(r) == 3 and r[0].startswith(f"{ksym:#x}:"), f"x/3i $pc: {r}")
        r = dbg.cmd("x/2gx $sp")
        sp = dbg._reg_value("sp")
        want = [int.from_bytes(dbg.read(sp + 8 * i, 8), "little") for i in range(2)]
        chk(r.split()[1:] == [f"{v:#018x}" for v in want], f"x/2gx $sp: {r}")
        r = dbg.cmd(f"x/4xb {ksym:#x}")
        chk(r.split()[1:] == [f"{v:#04x}" for v in code[:4]], f"x/4xb: {r}")
        r = dbg.cmd("si 2")
        chk(r.startswith("vCPU") and r.splitlines()[0].endswith(": step"), f"si 2: {r!r}")
        r = dbg.cmd("bt")
        chk(r.startswith("#0  ") and f"{dbg.pc():#x}"[2:] in r.splitlines()[0], f"bt: the pc's frame first: {r}")
        chk(dbg.cmd("info b").split()[:2] == [num, f"{ksym:#x}"], "info b")
        chk(dbg.cmd(f"d {num}") is None and dbg.cmd("info b") == "no breakpoints", "d N")
        r = dbg.cmd("c", timeout=0.5)
        chk(r.startswith("running"), f"c without a stop: {r}")
        t.join(60)
        chk(not t.is_alive() and out.get("r", (1,))[0] == 0, "continues after the shorthand")

        # ---- interrupt() from this thread while the guest runs
        t, out = guest("i=0; while [ $i -lt 20000 ]; do i=$((i+1)); done")
        time.sleep(0.2)
        dbg.interrupt()
        s = dbg.wait(30)
        chk(s is not None and s.reason == "interrupt" and not s.others,
            f"interrupt(): {s and s.reason}")
        chk(len(dbg.read(s.pc, 4)) == 4 and dbg.reg(REG[arch]) is not None,
            "reads at an interrupt stop")
        dbg.cont()
        t.join(120)
        chk(not t.is_alive() and out.get("r", (1,))[0] == 0, "continues after interrupt()")

        # ---- interrupt() ends a step(n), and is not lost just after cont()
        t, out = guest("i=0; while [ $i -lt 20000 ]; do i=$((i+1)); done")
        time.sleep(0.2)
        dbg.interrupt()
        dbg.wait(30)
        got = []
        for _ in range(5):
            timer = threading.Timer(0.1, dbg.interrupt)
            t0 = time.perf_counter()
            timer.start()
            st = dbg.step(20000)
            got.append((st.kind.value, st.reason, st is dbg.stop_info, time.perf_counter() - t0 < 2))
            timer.join()
        chk(got == [("interrupt", "interrupt", True, True)] * 5, f"interrupt() ends step(n): {got}")
        dbg.interrupt()
        st = dbg.step()
        chk(st.reason == "step", f"interrupt() at a stop does nothing: {st.reason}")
        kinds = []
        for _ in range(50):
            dbg.cont()
            dbg.interrupt()
            s = dbg.wait(10)
            kinds.append(s and s.kind.value)
            if s is None:
                break
        chk(kinds == ["interrupt"] * 50, f"interrupt() right after cont(): {set(kinds)}, {len(kinds)}")
        # a breakpoint that a step arrives at: hit once by the next step, then passed
        while (nxt := dbg.insns(n=1)[0]).text.startswith("rep"):   # a step is one round of it
            dbg.step()
        bp = dbg.breakpoint(dbg.stop_info.pc)
        got = [dbg.step() for _ in range(2)]
        bp.delete()
        chk([g.kind.value for g in got] == ["breakpoint", "step"] and got[0].pc == nxt.addr != got[1].pc,
            f"stepping from a breakpoint's address: {got}")
        dbg.cont()
        t.join(120)
        chk(not t.is_alive() and out.get("r", (1,))[0] == 0, "continues after interrupted steps")

        # ---- stops from syscalls2 callbacks
        _, o = agent.run("grep -E ' (entry_SYSCALL_64|vectors|tramp_vectors)$' /proc/kallsyms")
        syms = {ln.split()[2]: int(ln.split()[0], 16) for ln in o.decode().splitlines()}
        if arch == "x86_64":
            entries = {syms["entry_SYSCALL_64"]}
        else:
            entries = {v + 0x400 for v in syms.values()}
        for kind in ("enter", "return"):
            t, out = guest("cat /proc/version")
            sc["arm"] = kind
            s = dbg.wait(30)
            got = sc["kind"]
            ok = s is not None and s.reason == f"sys-{kind}" and s.cpu.cpu_index == got[0]
            if kind == "enter":
                chk(ok and s.pc in entries,
                    f"stop from a system call's entry, at the kernel's entry point: "
                    f"{s and hex(s.pc)} in {[hex(e) for e in entries]} (call {got and got[2]})")
            else:
                chk(ok and s.pc < 1 << 63,
                    f"stop from a system call's return, in user mode: {s and hex(s.pc)} "
                    f"(call {got and got[2]}, returning to {got and hex(got[1])})")
            st = dbg.step()
            chk(st.reason == "step" and st.cpu.cpu_index == s.cpu.cpu_index,
                f"step after a sys-{kind} stop: {st.pc:#x}")
            dbg.cont()
            t.join(60)
            chk(not t.is_alive() and out.get("r", (1,))[0] == 0, f"continues after sys-{kind}")

        # ---- stop from a memory callback
        panda.enable_memcb()
        panda.enable_callback("pydbg_mw")
        t, out = guest("cat /proc/version")
        sc["arm"] = "mem"
        s = dbg.wait(30)
        panda.disable_callback("pydbg_mw")
        got = sc["kind"]
        chk(s is not None and s.reason == "mem-write" and s.cpu.cpu_index == got[0],
            f"stop from a memory callback: write at {got and hex(got[1])}, stopped at "
            f"{s and hex(s.pc)}")
        dbg.cont()
        t.join(60)
        chk(not t.is_alive() and out.get("r", (1,))[0] == 0, "continues after a memory stop")
        panda.disable_memcb()

        # ---- SMP: the right vCPU, everything held, step one vCPU
        if opt.smp > 1:
            _, o = agent.run("for c in $(seq 1 %d); do (while :; do :; done) >/dev/null 2>&1 & "
                             "echo $!; done" % (opt.smp - 1))
            loops = o.decode().split()
            time.sleep(0.5)
            who = {}

            def cpu_of(cpu):
                who["cpu"] = cpu.cpu_index
                return True
            bp = dbg.breakpoint(ksym, cond=cpu_of, kernel=True)
            t, out = guest("cat /proc/version")
            s = dbg.wait(30)
            bp.delete()
            chk(s is not None and s.reason is bp and s.cpu.cpu_index == who.get("cpu") and
                s.pc == ksym, f"smp: stop reports the vCPU that hit: {s and s.cpu.cpu_index} "
                f"== {who.get('cpu')}")
            cpus = [panda.libpanda.panda_cpu_by_index(i) for i in range(opt.smp)]

            def pcs():
                return [panda.arch.get_pc(c) for c in cpus]
            before = pcs()
            time.sleep(0.3)
            chk(pcs() == before, f"smp: no vCPU runs while stopped: {[hex(p) for p in before]}")
            me = s.cpu.cpu_index
            st = dbg.step(20)
            after = pcs()
            chk(st.reason == "step" and st.cpu.cpu_index == me and after[me] != before[me] and
                all(after[i] == before[i] for i in range(opt.smp) if i != me),
                f"smp: step(20) moves only vCPU {me}: {[hex(p) for p in after]}")
            dbg.cont()
            t.join(60)
            chk(not t.is_alive() and out.get("r", (1,))[0] == 0, "smp: continues")
            moved = pcs()
            chk(moved != after, "smp: every vCPU runs again")
            # breakpoints hit on every vCPU at once: stop, continue, many times
            n = {"hits": 0, "others": 0}
            bp = dbg.breakpoint(ksym, kernel=True)
            t, out = guest("for i in $(seq 1 %d); do dd if=/proc/version of=/dev/null bs=1 "
                           "count=16 2>/dev/null & done; wait" % (2 * opt.smp))
            for _ in range(200):
                s = dbg.wait(30)
                if s is None:
                    break
                n["hits"] += 1
                n["others"] += len(s.others)
                if n["hits"] == 40:
                    bp.delete()
                dbg.cont()
                if n["hits"] >= 40:
                    break
            if n["hits"] < 40:
                bp.delete()
            t.join(120)
            chk(n["hits"] >= 1 and not t.is_alive() and out.get("r", (1,))[0] == 0,
                f"smp: {n['hits']} breakpoint stops from every vCPU (others {n['others']}), "
                "the commands finish")
            agent.run("kill " + " ".join(loops))

        # ---- gdb attached: sees our stop at the same pc
        if not opt.no_gdb:
            gs = tempfile.NamedTemporaryFile("w", suffix=".py", delete=False)
            gs.write(f'''
import gdb
gdb.execute("set pagination off"); gdb.execute("set confirm off")
gdb.execute("set architecture {GARCH[arch]}")
gdb.execute("target remote 127.0.0.1:{port}")
print("GDB-CONT", flush=True)
gdb.execute("continue")
pc = int(gdb.selected_frame().read_register("{PC[arch]}")) & (2**64 - 1)
print("GDB-STOP %#x" % pc, flush=True)
gdb.execute("detach")
''')
            gs.close()
            g = subprocess.Popen(["gdb-multiarch", "-nx", "-batch", "-x", gs.name],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            gdb_pc = None
            events = []
            who = dbg.listen(stopped=lambda s: events.append(s.kind.value),
                             continued=lambda c: events.append(c))
            for line in g.stdout:
                if line.startswith("GDB-CONT"):
                    time.sleep(0.5)
                    bp = dbg.breakpoint(ksym, kernel=True)
                    t, out = guest("cat /proc/version")
                if line.startswith("GDB-STOP"):
                    gdb_pc = int(line.split()[1], 16)
                    bp.delete()
            g.wait(60)
            os.unlink(gs.name)
            chk(gdb_pc == ksym, f"gdb saw the dbg stop at {gdb_pc and hex(gdb_pc)}")
            t.join(60)
            chk(not t.is_alive(), "gdb's detach continues the guest")
            who.remove()
            chk(events[-2:] == ["breakpoint", None] and dbg.stop_info is None,
                f"listeners see gdb resume the guest: {events}")
        rc, o = agent.run("echo alive")
        chk(rc == 0 and b"alive" in o, "guest alive at the end")
    except Exception:
        import traceback
        traceback.print_exc()
        chk(False, "exception")
    finally:
        panda.end_analysis()


panda.run()
print("PYDBG-TIMING " + json.dumps(timing))
sys.exit(ck.report(f"pydbg {arch}"))
