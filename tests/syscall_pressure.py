"""Many tasks blocked at once: every blocked call's return is still delivered.

Run: panda-python tests/syscall_pressure.py <images>/busybox-<arch>.json [--smp N] [--threads N]
(a tests/testmachine.py machine: x86_64, aarch64, riscv64)

tests/programs/scstress.c starts N threads (default 3000) that each block in FUTEX_WAIT on one
word, waits until all of them are in, then wakes them all with one FUTEX_WAKE; each thread then
exits. syscalls2 is loaded with on_all_sys_enter2 and on_all_sys_return2, so the engine keeps every
call for its return in its pending sets (2048 sets of 4 ways by default). The guest's ftrace
(raw_syscalls) is the reference. Checks:
- the program ran to its end (exit status 0) and ftrace lost nothing;
- syscalls2 reports as many FUTEX_WAIT entries on the shared word as the kernel has;
- each of those calls the kernel ended gets exactly one return from syscalls2, and the multiset of
  returned values is the kernel's (no return is lost, none is another call's);
- the engine evicted nothing and kept every call (its counters over the run).
The kernel's thread limit is raised first (threads-max), so that the guest can hold N threads.
"""
import argparse
import sys
from collections import Counter

import sclib
from testlib import Checks, progress
from testmachine import Agent, Machine, agent_key

PANDA_TEST = dict(area="syscalls", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "riscv64"], plugins=["syscalls2"],
                  variants=dict(smp=[1, 4]), timeout=1800,
                  xfail=[dict(when=dict(arch="riscv64"), reason="3,000 blocked tasks overfill some "
                              "pending sets (keyed by sscratch): their returns are evicted")])

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
ap.add_argument("--threads", type=int, default=3000)
opt = ap.parse_args()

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
    agent.run(f"echo {4 * opt.threads + 4096} > /proc/sys/kernel/threads-max")
    agent.put("/tmp/scstress", sclib.program("scstress", agent_key(machine.image)))
    sclib.ftrace_setup(agent, ncpu)
    st0 = sclib.stats(ffi, lib)
    trace.start()
    progress(f"{opt.threads} threads blocked in futex, then one wake")
    R["rc"] = sclib.ftrace_run(agent, f"/tmp/scstress futex {opt.threads}")
    R["calls"] = trace.stop()
    st1 = sclib.stats(ffi, lib)
    R["stats"] = {k: st1[k] - st0[k] for k in st1 if k != "pending"}
    R["ftrace"] = sclib.ftrace_events(agent, ncpu)
    panda.end_analysis()


panda.run()

if "rc" not in R:
    C.check("the workload ran", False, "the guest stopped before it")
    sys.exit(C.report())
nr = sclib.NR[arch]["futex"]
tasks, overrun = R["ftrace"]
C.check("the workload exited 0", R["rc"] == "0", R["rc"])
C.check("nothing was lost (ftrace overruns)", overrun == 0, overrun)
# the shared word: the address most of the program's FUTEX_WAIT calls name
waits = sclib.kernel_calls(tasks, lambda f: f["nr"] == nr and f["comm"] == "scstress" and
                           (f["args"][1] & 0x7f) == 0)
word = Counter(f["args"][0] for f, _ in waits).most_common(1)
word = word[0][0] if word else None
kernel = [(f, x) for f, x in waits if f["args"][0] == word]
ended = [x["ret"] for _, x in kernel if x is not None]
C.check(f"the kernel has {opt.threads} or more waits on the shared word", len(kernel) >= opt.threads,
        len(kernel))

calls = R["calls"]
mine = [c for c in calls if c.kind == sclib.ENTER and c.nr == nr and c.args[0] == word and
        (c.args[1] & 0x7f) == 0]
by_id = sclib.returns_by_id(calls)
C.check("syscalls2 reports each of the kernel's waits", len(mine) == len(kernel),
        dict(syscalls2=len(mine), kernel=len(kernel)))
rets = [by_id.get(c.id, []) for c in mine]
missing = sum(1 for r in rets if not r)
double = sum(1 for r in rets if len(r) > 1)
got = Counter(r[0].ret for r in rets if len(r) == 1)
want = Counter(ended)
C.check("each wait the kernel ended has exactly one return, with the kernel's values",
        not double and got == want,
        dict(waits=len(mine), without_return=missing, more_than_one=double,
             syscalls2=dict(got), kernel=dict(want)))
st = R["stats"]
C.check("the engine evicted no call and kept every one", st["evicted"] == 0 and st["not_kept"] == 0,
        st)
print(f"waits: kernel {len(kernel)}, syscalls2 {len(mine)}, without return {missing}; engine {st}")
sys.exit(C.report(f"SYSCALL_PRESSURE arch={arch} smp={opt.smp} threads={opt.threads}"))
