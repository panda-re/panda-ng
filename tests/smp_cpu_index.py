#!/usr/bin/env python3
"""Round-robin SMP: block callbacks get the vCPU that runs them (Linux guest).

Run: panda-python tests/smp_cpu_index.py <dir>/busybox-<arch>.json [--smp 2] [--accel tcg,thread=single]
(tests/testmachine.py's machine at --smp vCPUs, loaded under --accel.)

Under round-robin TCG (thread=single, -icount, or a target without MTTCG) the vCPUs share
translated blocks. QEMU's plugin code generation used to put the translating vCPU's index into a
block as a constant when the vCPU had no CF_PARALLEL, which round-robin vCPUs never have, so a block
translated by one vCPU and run by another called its callbacks with the first one's index, and
PANDA callbacks got the wrong CPUState. tests/smp_cpu_index_mips.py shows the guest-visible effect
on a target whose block start syncs the pc.

A busy shell loop runs pinned on every vCPU while start_block_exec and end_block_exec callbacks
compare their cpu with the running vCPU (get_cpu(), current_cpu). insn_exec and memory callbacks
take their index the same way (tests/smp_cpu_index_mips.py --cb insn covers insn_exec). Checks: the
guest has the vCPUs; the loops were still running at the end; every vCPU ran --blocks blocks with
the callbacks on; no callback got another vCPU; the callbacks name every vCPU. With --accel
tcg,thread=multi (MTTCG) the same checks hold, and did before the fix.

The callbacks are on for a fixed number of blocks per vCPU, not for a fixed amount of guest work:
the guest clock follows the host's, so a Python callback on every block slows the guest against
its own timer, and a guest kernel then spends most of its blocks in tick work and in spinning on
locks the other (descheduled) vCPU holds. Waiting for a fixed loop to finish under that took over
4 minutes on aarch64 (under 30 s on x86_64).
"""
import argparse
import collections
import sys
import threading
import time

from testlib import Checks, progress
from testmachine import Agent, Machine

PANDA_TEST = dict(area="engine", tier="guest", fixture="testmachine", arches=["x86_64", "aarch64"],
                  variants=dict(smp=dict(values=[2, 4], default=2)), timeout=900)

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=2)
ap.add_argument("--accel", default="tcg,thread=single")
ap.add_argument("--blocks", type=int, default=200000, help="blocks per vCPU with the callbacks on")
ap.add_argument("--limit", type=float, default=300, help="seconds to wait for them")
opt = ap.parse_args()

m = Machine(opt.image, smp=opt.smp)
panda = m.panda(extra_args=["-accel", opt.accel])
arch = m.arch
C = Checks(arch)
agent = Agent(panda)

lock = threading.Lock()
on = [False]
named = {k: collections.Counter() for k in ("start", "end")}
ran = collections.Counter()
wrong = collections.Counter()


def seen(kind, cpu):
    if not on[0]:
        return
    run = panda.get_cpu()
    with lock:
        named[kind][cpu.cpu_index] += 1
        if kind == "start":
            ran[run.cpu_index] += 1
        if cpu != run:
            wrong[kind] += 1


@panda.cb_start_block_exec(name="sci_start", enabled=False)
def _start(cpu, tb):
    seen("start", cpu)


@panda.cb_end_block_exec(name="sci_end", enabled=False)
def _end(cpu, tb):
    seen("end", cpu)


out = {}


@panda.queue_blocking
def drive():
    try:
        m.revert(panda, agent, timeout=300)
        rc, o = agent.run("nproc")
        out["nproc"] = o.decode().strip()
        progress(f"a busy loop on each of {opt.smp} vCPUs under {opt.accel}, "
                 f"callbacks on for {opt.blocks} blocks per vCPU")
        rc, o = agent.run("; ".join(f"taskset {1 << c:x} sh -c 'while :; do :; done' >/dev/null 2>&1 & echo $!"
                                    for c in range(opt.smp)))
        pids = o.decode().split()
        out["pids"] = pids
        on[0] = True
        panda.enable_callback("sci_start")
        panda.enable_callback("sci_end")
        t0 = time.time()
        while time.time() - t0 < opt.limit and \
                min(ran[c] for c in range(opt.smp)) < opt.blocks:
            time.sleep(0.1)
        on[0] = False
        panda.disable_callback("sci_start")
        panda.disable_callback("sci_end")
        out["secs"] = time.time() - t0
        out["run"] = agent.run(f"kill -0 {' '.join(pids)} && kill {' '.join(pids)} && echo ok")
    except Exception as e:
        out["error"] = repr(e)
    panda.end_analysis()


panda.run()

rc, o = out.get("run", (None, b""))
print(f"callbacks by named cpu {({k: dict(v) for k, v in named.items()})}, by running cpu {dict(ran)}, "
      f"wrong {dict(wrong)}, {out.get('secs', 0):.1f} s")
C.check("the guest has the vCPUs asked for", out.get("nproc") == str(opt.smp), out.get("nproc"))
C.check("a loop started on every vCPU", len(out.get("pids", [])) == opt.smp, out.get("pids"))
C.check("the loops were still running at the end", rc == 0 and o.strip() == b"ok",
        out.get("error") or (rc, o[-300:]))
C.check(f"every vCPU ran {opt.blocks} blocks with the callbacks on",
        all(ran[c] >= opt.blocks for c in range(opt.smp)), (dict(ran), f"{out.get('secs', 0):.1f} s"))
for kind in ("start", "end"):
    n = sum(named[kind].values())
    C.check(f"every {kind} callback got the running vCPU", n > 0 and wrong[kind] == 0, (wrong[kind], n))
    C.check(f"the {kind} callbacks name every vCPU", set(named[kind]) == set(range(opt.smp)),
            dict(named[kind]))
sys.exit(C.report(f"smp_cpu_index {arch} smp{opt.smp} {opt.accel}"))
