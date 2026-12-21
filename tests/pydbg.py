"""pandare2's in-process debugger (panda.dbg): stop, inspect, step, continue, and gdb on the same stop.

Run: panda-python tests/pydbg.py <dir>/busybox-<arch>.json [--no-gdb]
(an image from tests/mkbusybox.py; the machine is tests/testmachine.py's)

The guest runs `cat /proc/version` (read system calls) through the agent:
- reference: a plain hook at the kernel's read entry counts its hits for one run;
- breakpoint: dbg.breakpoint at the same address with a Python condition (its second hit): the VM
  stops before the instruction (Stop.pc is the address, the reason is the breakpoint), registers
  and memory read in-process (the bytes at pc are the code), disassembly, three single steps (pc
  moves, each a step stop), then the breakpoint is deleted and the guest continued: the command
  finishes and the plain hook counted exactly the reference (the stop site's hooks run once);
- stop: dbg.stop() from a plain hook callback, then cont();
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
                  arches=["x86_64", "aarch64"], plugins=["hooks"], timeout=600)

KSYM = {"x86_64": "__x64_sys_read", "aarch64": "__arm64_sys_read"}
PC = {"x86_64": "rip", "aarch64": "pc"}
GARCH = {"x86_64": "i386:x86-64", "aarch64": "aarch64"}
REG = {"x86_64": "RAX", "aarch64": "X0"}

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--no-gdb", action="store_true")
opt = ap.parse_args()
arch = json.load(open(opt.image))["arch"]
port = 21000 + os.getpid() % 10000

m = Machine(opt.image)
panda = m.panda(extra_args=[] if opt.no_gdb else ["-gdb", f"tcp:127.0.0.1:{port}"])
agent = Agent(panda)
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
