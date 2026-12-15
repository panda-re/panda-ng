"""A full pending set evicts its oldest call, whichever vCPU entered it.

Run: panda-python tests/syscall_evict_age.py <images>/busybox-<arch>.json [--smp N] [--rounds R]
(a tests/testmachine.py machine with N >= 2 vCPUs, default 4: x86_64, aarch64, riscv64)

The engine is given one pending set of 4 ways (PANDA_SYSCALL_PAIR_SETS_LOG=0), so that a call
kept while the set is full evicts another: the oldest, which is the one whose return is furthest
away in a set of calls that all block. syscalls2 is loaded with on_all_sys_enter2 and
on_all_sys_return2. Load is skewed: the agent and everything it starts run on vCPU 0, which first
makes some 100,000 calls (`dd bs=1`); the last vCPU makes almost none, so its calls' entry counts
(the engine's ages, per vCPU) are far below vCPU 0's. Then, R times: three `sleep 2` on vCPU 0 (old
calls), then, in the foreground, a shell on the last vCPU that starts `usleep 300000` (a newer
call), sleeps 20 ms itself and starts `usleep 280000`. vCPU 0 is idle meanwhile (its shell waits
for that one), so the set holds vCPU 0's old calls, kept before the new sleep, and nothing on
vCPU 0 evicts them. A vCPU's last kept call is pinned only against other vCPUs, so the last
vCPU's next call after its first sleep finds the set full and evicts a record while calls older
than that sleep are still kept, whatever the timing.
Then two more sleeps and a burst of short calls on vCPU 0, which find the set full.
The order of the calls is the order syscalls2 reports them in. When a full set evicts its oldest
call, a call evicted before its return leaves no older call behind in the set: so if the last
vCPU's sleep gets no return, no call entered before it may get a return after it (after that
task's next call, which it makes once its sleep has returned). Checks:
- the workload ran, and the engine evicted calls;
- no call older than an evicted sleep of the last vCPU outlived it (the victim was the oldest).
"""
import argparse
import os
import re
import sys

import sclib
from testlib import Checks, progress
from testmachine import Agent, Machine

PANDA_TEST = dict(area="syscalls", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "riscv64"], plugins=["syscalls2"],
                  variants=dict(smp=dict(values=[4], default=4)), timeout=1200,
                  xfail=[dict(when=dict(), reason="a full set evicts the call with the lowest per-vCPU "
                              "entry count, not the oldest: a lightly loaded vCPU's calls lose")])

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=4)
ap.add_argument("--rounds", type=int, default=8)
opt = ap.parse_args()

os.environ["PANDA_SYSCALL_PAIR_SETS_LOG"] = "0"
machine = Machine(opt.image, smp=opt.smp)
arch = machine.arch
C = Checks(arch)
panda = machine.panda()
agent = Agent(panda)
panda.load_plugin("syscalls2")
ffi, lib = sclib.engine(panda)
trace = sclib.Sc2Calls(panda, arch, ffi, lib)
R = {}


@panda.queue_blocking
def drive():
    machine.revert(panda, agent)
    ncpu = int(agent.run("nproc")[1])
    last = 1 << (ncpu - 1)
    R["ncpu"] = ncpu
    # the kernel's CPU number: its vCPU's index (riscv64: the hart, which OpenSBI's boot lottery
    # may give any kernel CPU number)
    R["vcpu"] = {c: c for c in range(ncpu)}
    if arch in ("riscv64", "riscv32"):
        info = agent.run("cat /proc/cpuinfo")[1].decode()
        R["vcpu"].update((int(c), int(h)) for c, h in
                         re.findall(r"^processor\s*:\s*(\d+)\s*\nhart\s*:\s*(\d+)", info, re.M))
    agent.run("taskset -p 1 1 > /dev/null")            # the agent (init) and its children: vCPU 0
    progress("skew: 100,000 calls on vCPU 0")
    agent.run("dd if=/dev/zero of=/dev/null bs=1 count=50000 2> /dev/null")
    st0 = sclib.stats(ffi, lib)
    trace.start()
    progress(f"{opt.rounds} rounds: three old sleeps on vCPU 0, new ones on vCPU {ncpu - 1}")
    _, out = agent.run(f"for i in $(seq {opt.rounds}); do sleep 2 & sleep 2 & sleep 2 & usleep 100000; "
                       f"taskset {last:#x} sh -c 'usleep 300000 & usleep 20000; usleep 280000 & wait'; "
                       f"sleep 1 & sleep 1 & "
                       f"dd if=/dev/zero of=/dev/null bs=1 count=500 2> /dev/null; wait; done; echo rc=$?")
    R["rc"] = out.decode(errors="replace").rsplit("rc=", 1)[-1].strip()
    R["calls"] = trace.stop()
    st1 = sclib.stats(ffi, lib)
    R["stats"] = {k: st1[k] - st0[k] for k in st1 if k != "pending"}
    panda.end_analysis()


panda.run()

if "rc" not in R:
    C.check("the workload ran", False, "the guest stopped before it")
    sys.exit(C.report())
sleeps = sclib.NR[arch]["sleeps"]
calls = R["calls"]
by_id = sclib.returns_by_id(calls)
ret_at = {}                                     # id: the index of its (first) return
for i, c in enumerate(calls):
    if c.kind == sclib.RETURN and c.id is not None and c.id not in ret_at:
        ret_at[c.id] = i
lastcpu, busycpu = R["vcpu"][R["ncpu"] - 1], R["vcpu"][0]
new = [(i, c) for i, c in enumerate(calls) if c.kind == sclib.ENTER and c.nr in sleeps and c.cpu == lastcpu]
old = [c for c in calls if c.kind == sclib.ENTER and c.nr in sleeps and c.cpu == busycpu]
lost_new = [(i, c) for i, c in new if c.id not in by_id]
lost_old = [c.id for c in old if c.id not in by_id]
bad = []
for i, b in lost_new:
    # the task's next call on that vCPU: made after its sleep returned
    j = next((k for k in range(i + 1, len(calls)) if calls[k].kind == sclib.ENTER and
              calls[k].cpu == lastcpu), None)
    if j is None:
        continue
    outlived = [c for c in calls[:i] if c.kind == sclib.ENTER and c.id in ret_at and ret_at[c.id] > j]
    if outlived:
        bad.append(dict(evicted=dict(id=b.id, age=b.id >> 8),
                        older_kept=[dict(cpu=c.cpu, nr=c.nr, age=c.id >> 8) for c in outlived[:4]]))
st = R["stats"]
C.check("the workload exited 0", R["rc"] == "0", R["rc"])
C.check("the engine evicted calls from its one set", st["evicted"] > 0, st)
C.check(f"the last vCPU's sleeps ({2 * opt.rounds}) were seen", len(new) >= 2 * opt.rounds, len(new))
C.check("a call evicted before its return was the oldest in the set (none older outlived it)",
        not bad, dict(violations=len(bad), of_evicted=len(lost_new), first=bad[:2]))
print(f"last vCPU's sleeps {len(new)} ({len(lost_new)} without return, {len(bad)} with an older call "
      f"kept); vCPU 0's sleeps {len(old)} ({len(lost_old)} without return); engine {st}")
new = [c for _, c in new]
# the engine's age of a call: its vCPU's entry count (id >> 8)
print("ages: last vCPU's sleeps", [c.id >> 8 for c in new][:8], "vCPU 0's sleeps",
      [(c.id >> 8, c.id in by_id) for c in old][:12])
print("entries per vCPU in the window:", {k: sum(1 for c in calls if c.kind == sclib.ENTER and c.cpu == k)
                                         for k in range(R["ncpu"])})
sys.exit(C.report(f"SYSCALL_EVICT_AGE arch={arch} smp={opt.smp} rounds={opt.rounds}"))
