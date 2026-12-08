"""A call the syscall trap's consumer skips never reaches syscalls2 as an entry.

Run: panda-python tests/syscall_skip.py <images>/busybox-<arch>.json [--count N]
(a tests/testmachine.py machine: x86_64, aarch64, arm)

Two consumers of system calls at once: syscalls2 (the engine's pairing, with on_all_sys_enter2
and on_all_sys_return2) and a plugin-API syscall-event consumer
(qemu_plugin_register_syscall_event_cb) that watches getpid and skips each one at its entry,
returning 777 without entering the kernel. tests/programs/scstress.c calls getpid N times
(default 200) and exits 0 if every call returned 777. The guest's ftrace (raw_syscalls) is the
reference: the kernel sees none of them. Checks:
- the skip took effect (the program exited 0, the kernel saw no getpid);
- syscalls2 reports no getpid entry either (a skipped call is not a call the kernel made);
- no call stays pending in the engine for the skipped calls: its pending count is back where it
  was, and nothing was evicted to make room for them.
"""
import argparse
import sys

import sclib
from testlib import Checks, progress
from testmachine import Agent, Machine, agent_key

PANDA_TEST = dict(area="syscalls", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "arm"], plugins=["syscalls2"], timeout=900,
                  xfail=[dict(when=dict(), reason="the engine's entry runs before the trap's consumer "
                              "skips the call: syscalls2 reports it, and its record stays pending")])

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
ap.add_argument("--count", type=int, default=200)
opt = ap.parse_args()

SKIPPED = 777
machine = Machine(opt.image, smp=opt.smp)
arch = machine.arch
C = Checks(arch)
panda = machine.panda()
agent = Agent(panda)
panda.load_plugin("syscalls2")
ffi, lib = sclib.engine(panda)
trace = sclib.Sc2Calls(panda, arch, ffi, lib)
nr = sclib.NR[arch]["getpid"]
P, L = panda.ffi, panda.libpanda
ABI = {"x86_64": L.QEMU_PLUGIN_SYSCALL_ABI_X86_64, "aarch64": L.QEMU_PLUGIN_SYSCALL_ABI_AARCH64,
       "arm": L.QEMU_PLUGIN_SYSCALL_ABI_ARM}[arch]
skips = [0]


@P.callback("qemu_plugin_syscall_event_cb_t")
def skip_enter(ident, vcpu, sc, opaque):
    if sc.abi == ABI and sc.num == nr:
        sc.skip = True
        sc.ret = SKIPPED
        skips[0] += 1


@P.callback("qemu_plugin_syscall_event_cb_t")
def skip_return(ident, vcpu, sc, opaque):
    pass


R = {}


@panda.queue_blocking
def drive():
    machine.revert(panda, agent)
    ncpu = int(agent.run("nproc")[1])
    agent.put("/tmp/scstress", sclib.program("scstress", agent_key(machine.image)))
    sclib.ftrace_setup(agent, ncpu)
    R["registered"] = bool(L.qemu_plugin_register_syscall_event_cb(0, skip_enter, skip_return, P.NULL))
    R["watched"] = bool(L.qemu_plugin_syscall_watch(0, ABI, nr, 1))           # QEMU_PLUGIN_SYSCALL_ENTER
    agent.run("true")
    st0 = sclib.stats(ffi, lib)
    trace.start()
    progress(f"{opt.count} getpid calls, each skipped by the trap's consumer")
    R["rc"] = sclib.ftrace_run(agent, f"/tmp/scstress getpid {opt.count}")
    R["calls"] = trace.stop()
    agent.run("true")
    st1 = sclib.stats(ffi, lib)
    R["stats0"], R["stats1"] = st0, st1
    R["ftrace"] = sclib.ftrace_events(agent, ncpu)
    panda.end_analysis()


panda.run()

if "rc" not in R:
    C.check("the workload ran", False, "the guest stopped before it")
    sys.exit(C.report())
tasks, overrun = R["ftrace"]
kernel = sclib.kernel_calls(tasks, lambda f: f["nr"] == nr and f["comm"] == "scstress")
C.check("the syscall-event consumer registered and watches getpid",
        R["registered"] and R["watched"], dict(registered=R["registered"], watched=R["watched"]))
C.check("the skip took effect: every getpid returned 777 and the kernel saw none",
        R["rc"] == "0" and not kernel and skips[0] >= opt.count,
        dict(rc=R["rc"], kernel_getpids=len(kernel), skipped=skips[0]))
mine = [c for c in R["calls"] if c.kind == sclib.ENTER and c.nr == nr]
C.check("syscalls2 reports no entry for a skipped call", not mine,
        f"{len(mine)} getpid entries, {skips[0]} skipped")
st0, st1 = R["stats0"], R["stats1"]
grew = st1["pending"] - st0["pending"]
C.check("no skipped call stays pending in the engine", grew <= 2 and st1["evicted"] == st0["evicted"],
        dict(pending_before=st0["pending"], pending_after=st1["pending"],
             evicted=st1["evicted"] - st0["evicted"], kept=st1["kept"] - st0["kept"]))
sys.exit(C.report(f"SYSCALL_SKIP arch={arch} count={opt.count}"))
