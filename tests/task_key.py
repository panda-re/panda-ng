"""The task key (panda/task-locator.h) that system-call pairing reads, through pandare2's
Panda.task_key, with linux_task's locator.

Run: panda-python tests/task_key.py <images>/busybox-<arch>.json [--smp N]
Eight concurrent shells each exec twice (three images in one task); each getpid return records
the key. The checks: the key is the locator's (REG or WORD, not the call key or none), one key
per task across its execs, distinct keys for the eight tasks alive together, and on the targets
whose locator has a current task (MIPS, loongarch64) panda_task_current is one thread_info per
task, distinct between them.
"""
import argparse
import sys

from testlib import Checks
from testmachine import Agent, Machine

PANDA_TEST = dict(area="syscalls", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "arm", "riscv32", "riscv64", "mipsel", "mips", "mips64el",
                          "mips64", "ppc", "ppc64", "loongarch64"],
                  plugins=["syscalls2", "linux_task"], variants=dict(smp=[1, 4]), timeout=900)

TASKS = 8
ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
opt = ap.parse_args()
m = Machine(opt.image, smp=opt.smp)
panda = m.panda()
agent = Agent(panda)
panda.load_plugin("syscalls2", {"load-info": False})
CURRENT = m.arch.startswith("mips") or m.arch == "loongarch64"
rec = []        # (pid, key kind, key, panda_task_current, vCPU)
st = {"on": False}


@panda.ppp("syscalls2", "on_sys_getpid_return")
def getpid_return(cpu, pc):
    if st["on"]:
        kind, key = panda.task_key(cpu)
        rec.append((panda.arch.get_retval(cpu, convention="syscall"), kind, key,
                    panda.libpanda.panda_task_current(cpu), cpu.cpu_index))


SCRIPTS = {"/tmp/t1.sh": b"#!/bin/sh\necho $$\nsleep 0.3\nexec sh /tmp/t2.sh\n",
           "/tmp/t2.sh": b"#!/bin/sh\necho $$\nsleep 0.3\nexec sh /tmp/t3.sh\n",
           "/tmp/t3.sh": b"#!/bin/sh\necho $$\n"}
out = {}


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    name = panda.libpanda.panda_task_locator_name()
    out["locator"] = None if name == panda.ffi.NULL else panda.ffi.string(name).decode()
    for p, d in SCRIPTS.items():
        agent.put(p, d)
    st["on"] = True
    out["run"] = agent.run(f"for i in $(seq {TASKS}); do sh /tmp/t1.sh & done; wait")
    st["on"] = False
    panda.end_analysis()


panda.run()
C = Checks(m.arch)
status, text = out.get("run", (None, b""))
pids = {int(x) for x in text.decode(errors="replace").split() if x.isdigit()}
bypid = {}
for pid, kind, key, cur, vcpu in rec:
    if pid in pids:
        bypid.setdefault(pid, []).append((kind, key, cur, vcpu))
kinds = sorted({r[1] for r in rec})
first = {p: v[0][1] for p, v in bypid.items()}
print(f"locator {out.get('locator')}, {len(rec)} getpid returns, kinds {kinds}, "
      f"vCPUs {sorted({r[4] for r in rec})}")
for p in sorted(bypid)[:3]:
    print("  pid", p, [(k, hex(v), hex(c), n) for k, v, c, n in bypid[p][:3]])
C.check("the shells ran", status == 0 and len(pids) == TASKS, (status, len(pids)))
C.check("linux_task is the locator", out.get("locator") == "linux_task", out.get("locator"))
C.check("every key is the locator's (reg or word)",
        rec and all(r[1] in ("reg", "word") for r in rec), kinds)
C.check("one key per task across its execs",
        len(bypid) == TASKS and all(len(v) >= 3 and len({x[1] for x in v}) == 1 for v in bypid.values()),
        {p: sorted({hex(x[1]) for x in v}) for p, v in bypid.items() if len({x[1] for x in v}) != 1})
C.check("distinct keys for the tasks alive together", len(set(first.values())) == TASKS,
        sorted(hex(k) for k in first.values()))
if CURRENT:
    C.check("panda_task_current is one value per task, distinct between tasks",
            all(len({x[2] for x in v}) == 1 and v[0][2] for v in bypid.values()) and
            len({v[0][2] for v in bypid.values()}) == TASKS,
            {p: sorted({hex(x[2]) for x in v}) for p, v in bypid.items()})
sys.exit(C.report(f"TASK_KEY arch={m.arch} smp={opt.smp}"))
