"""syscalls2 unloaded and loaded again while every vCPU is making system calls.

Run: panda-python tests/syscall_unload.py <images>/busybox-<arch>.json [--smp N] [--cycles C]
(a tests/testmachine.py machine, default 4 vCPUs: x86_64, aarch64, riscv64)

A `dd bs=1` pinned to each vCPU and a few tasks blocked in sleeps keep calls entering, returning
and pending on every vCPU. C times (default 100): syscalls2 is loaded with an on_all_sys_return2
subscriber (the engine pairs every call), the guest runs for a moment, and syscalls2 is unloaded
(the engine's pairing consumer is released; blocks translated while it was loaded may still be
in flight on the other vCPUs). Checks:
- no crash: the engine keeps running and the agent answers after the last cycle;
- calls were pending at the unloads (the case is exercised);
- after each unload nothing is delivered to the subscriber and the engine holds no pending call;
- syscalls2 loaded once more pairs again: a short workload's calls all return;
- the same once without closing pandare2's handle on the plugin's library (pandare2's own
  unload_plugin keeps it, so the library is not unmapped and init_plugin runs again on the old
  state): a known bug, listed in GAPS.
The cycles close that handle after each unload, so that each load starts the plugin afresh.

linux_task (task-locator consumer) is not on main yet; once it is, it gets the same cycle.
"""
import argparse
import sys
import time

import sclib
from testlib import Checks, progress
from testmachine import Agent, Machine

# Known bugs: GAP while they fail, XPASS (a failure of the run) once fixed.
GAPS = {"loaded again with pandare2's handle kept, it pairs":
        "syscalls2 keeps what it told the engine (engine_want) across an unload; with its library "
        "still mapped, a second load never routes returns to the engine's new pairing state"}

PANDA_TEST = dict(area="syscalls", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "riscv64"], plugins=["syscalls2"],
                  variants=dict(smp=dict(values=[4], default=4)), timeout=1800,
                  xfail=[dict(when=dict(), reason="the engine crashes (SIGSEGV in sc_keep_k): blocks "
                              "translated before the consumer's release read its state after it is NULL")])

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=4)
ap.add_argument("--cycles", type=int, default=100)
opt = ap.parse_args()

machine = Machine(opt.image, smp=opt.smp)
arch = machine.arch
C = Checks(arch, GAPS)
panda = machine.panda()
agent = Agent(panda)
ffi, lib = sclib.engine(panda)
R = dict(pending=[], after=[], late=0, cycles=0)
live = {"gone": False, "n": 0}


# Calls that never return past the call: exit and exit_group, rt_sigreturn (it returns to the
# interrupted code), and execve/execveat that succeed. The workload's ls processes make all three.
NO_RETURN = {"x86_64": {60, 231, 15, 59, 322}, "aarch64": {93, 94, 139, 221, 281},
             "riscv64": {93, 94, 139, 221, 281}}


def loaded():
    return panda.libpanda.panda_get_plugin_by_name(b"syscalls2") != panda.ffi.NULL


def load(i):
    panda.load_plugin("syscalls2")

    @panda.ppp("syscalls2", "on_all_sys_return2", name=f"unload_ret{i}", observe_only=True)
    def ret(cpu, pc, call, ctx):
        live["n"] += 1
        if live["gone"]:
            R["late"] += 1


def unload(close=True):
    """Unload syscalls2; close: also pandare2's own handle on its library, so that it is
    unmapped and a load starts it afresh, as a C embedder's unload does"""
    panda.unload_plugin("syscalls2")
    deadline = time.time() + 30
    while loaded() and time.time() < deadline:
        time.sleep(0.005)
    live["gone"] = not loaded()
    if close and live["gone"] and "syscalls2" in panda.plugins:
        panda.ffi.dlclose(panda.plugins.pop("syscalls2"))
    return live["gone"]


def pairs(suffix):
    """syscalls2's calls in a short workload: (entries, entries without a return), the calls that
    never return left out"""
    trace = sclib.Sc2Calls(panda, arch, ffi, lib, suffix=suffix)
    trace.start()
    agent.run("for i in $(seq 20); do ls / > /dev/null; done")
    calls = trace.stop()
    trace.close()
    ls = [c for c in calls if c.kind == sclib.ENTER and c.id is not None
          and c.nr not in NO_RETURN[arch]]
    by_id = sclib.returns_by_id(calls)
    return len(ls), sum(1 for c in ls if c.id not in by_id)


@panda.queue_blocking
def drive():
    machine.revert(panda, agent)
    ncpu = int(agent.run("nproc")[1])
    storm = " ".join(f"taskset {1 << c:#x} dd if=/dev/zero of=/dev/null bs=1 count=100000000 "
                     f"2> /dev/null &" for c in range(ncpu))
    agent.run(f"({storm} for i in 1 2 3 4 5 6 7 8; do sleep 1000 & done; wait) "
              "> /dev/null 2>&1 < /dev/null &")
    # pandare2's own unload keeps its handle on the plugin's library: the library stays mapped,
    # and a load runs init_plugin again on the state the last run left
    progress("syscalls2 loaded, unloaded and loaded again in place")
    load("kept0")
    live["gone"] = False
    R["kept_before"] = pairs("kept0")
    unload(close=False)
    load("kept1")
    live["gone"] = False
    R["kept_after"] = pairs("kept1")
    print(f"handle kept: first load {R['kept_before']}, second load {R['kept_after']} "
          "(entries, without return)", flush=True)
    unload()
    progress(f"{opt.cycles} load/unload cycles under a storm on {ncpu} vCPUs")
    for i in range(opt.cycles):
        load(i)
        live["gone"] = False
        time.sleep(0.05 + (i % 5) * 0.02)
        R["pending"].append(sclib.stats(ffi, lib)["pending"])
        if not unload():
            R["stuck"] = i
            break
        R["after"].append(sclib.stats(ffi, lib)["pending"])
        R["cycles"] = i + 1
    progress("the storm stopped; syscalls2 once more")
    agent.run("killall dd sleep > /dev/null 2>&1; true")
    load("final")
    live["gone"] = False
    R["final"] = pairs("final")
    _, out = agent.run("echo rc=$?")
    R["rc"] = out.decode(errors="replace").rsplit("rc=", 1)[-1].strip()
    panda.end_analysis()


panda.run()

C.check(f"{opt.cycles} cycles, no crash, the agent answers after them",
        R["cycles"] == opt.cycles and R.get("rc") == "0",
        dict(cycles=R["cycles"], stuck=R.get("stuck"), rc=R.get("rc")))
C.check("calls were pending at the unloads", sum(1 for p in R["pending"] if p) >= opt.cycles // 2,
        R["pending"][:20])
C.check("nothing pending in the engine after each unload", not any(R["after"]), R["after"][:20])
C.check("no return delivered after an unload", R["late"] == 0, R["late"])
# the calls blocked when the window closes (the shells' wait4) have no return yet
n, missing = R.get("final", (0, 0))
C.check("loaded again, it pairs: the workload's calls return", n > 200 and missing <= 5,
        dict(enters=n, without_return=missing))
n0, m0 = R.get("kept_before", (0, 0))
n1, m1 = R.get("kept_after", (0, 0))
C.check("loaded again with pandare2's handle kept, it pairs", n0 > 200 and m0 <= 5 and n1 > 200 and m1 <= 5,
        dict(first_load=dict(enters=n0, without_return=m0), second_load=dict(enters=n1, without_return=m1)))
print(f"cycles {R['cycles']}; pending at unload: max {max(R['pending'] or [0])}, "
      f"median {sorted(R['pending'] or [0])[len(R['pending']) // 2]}; returns seen {live['n']}")
sys.exit(C.report(f"SYSCALL_UNLOAD arch={arch} smp={opt.smp} cycles={opt.cycles}"))
