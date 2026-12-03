"""Callbacks with a process filter (panda_callback_set_proc_filter): the dispatcher skips them on a
vCPU whose current process satisfies none of their filters.

Run: panda-python tests/cb_proc_filter.py <dir>/busybox-<arch>.json [--smp N] [--runs R]

On a busybox test machine with osi_isf (the kernel's ISF next to it): two process filters, by the
names of two copies of fastcov (pfcbname, pfcbother), and two Python before_block_exec callbacks,
each with one of them (panda.set_callback_proc_filter). The copies run in turn, while a shell loop
runs on the other vCPU. Checks:
- each callback runs, and only on a vCPU whose filter mask (panda.proc_filter_mask) has its
  filter: never in the other copy, the shell loop, or the kernel threads;
- the workload finishes (a filtered block callback does not stall a guest with more vCPUs);
- a callback type the dispatcher does not filter refuses a filter (ValueError), an unknown
  callback name raises RuntimeError.
--smp 1 for the machines that boot one CPU (mips).
"""
import argparse
import base64
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "programs"))
import testlib  # noqa: E402
import fastcov_programs  # noqa: E402
from testmachine import Agent, Machine, agent_key  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=2)
ap.add_argument("--runs", type=int, default=20)
opt = ap.parse_args()

m = Machine(opt.image, smp=opt.smp)
args = m.image["extra_args"]
kernel = args[args.index("-kernel") + 1]
isf = os.path.join(os.path.dirname(kernel), f"cosi.{os.path.basename(kernel).rsplit('.', 1)[1]}.json.xz")
panda = m.panda()
agent = Agent(panda)
checks = testlib.Checks(panda.arch_name)
panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_isf", {"isf": isf})

NAMES = ("pfcbname", "pfcbother")
FID = {n: panda.proc_filter_add(name=n) for n in NAMES}
S = {n: {"calls": 0, "bad": 0, "cpus": set()} for n in NAMES}


def counter(n):
    bit = 1 << FID[n]

    def blocks(cpu, tb):
        s = S[n]
        s["calls"] += 1
        s["cpus"].add(cpu.cpu_index)
        if not panda.proc_filter_mask(cpu) & bit:
            s["bad"] += 1
    return blocks


for n in NAMES:
    panda.cb_before_block_exec(name=n)(counter(n))
    panda.set_callback_proc_filter(n, FID[n])


@panda.cb_after_machine_init
def unfilterable(cpu):
    pass


try:
    panda.set_callback_proc_filter("unfilterable", FID["pfcbname"])
    refused = "accepted"
except ValueError as e:
    refused = str(e)
checks.check("an unsupported callback type refuses a filter", "not supported" in refused, refused)
try:
    panda.set_callback_proc_filter("no_such_callback", 0)
    unknown = "accepted"
except RuntimeError as e:
    unknown = str(e)
checks.check("an unknown callback name raises RuntimeError", "no_such_callback" in unknown, unknown)


@panda.hypercall(testlib.MAGIC)
def hc(cpu):
    pass


elf = base64.b64decode(fastcov_programs.PROGRAMS[agent_key(m.image)])
W = ("i=0; while [ $i -lt 3000 ]; do i=$((i+1)); done & "
     f"j=0; while [ $j -lt {opt.runs} ]; do /tmp/pfcbname; /tmp/pfcbother; j=$((j+1)); done; wait")
T = {}


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    for n in NAMES:
        agent.put("/tmp/" + n, elf)
    t = time.monotonic()
    agent.run(W)
    T["run"] = time.monotonic() - t
    panda.end_analysis()


panda.run()
print("CBPF", agent_key(m.image), f"smp={opt.smp}", "run=%.2fs" % T.get("run", -1),
      {n: {"calls": S[n]["calls"], "bad": S[n]["bad"], "cpus": sorted(S[n]["cpus"])} for n in NAMES},
      flush=True)
checks.check("the workload finishes", "run" in T, T)
for n in NAMES:
    checks.check(f"{n}: the filtered callback runs", S[n]["calls"] > 0, S[n]["calls"])
    checks.check(f"{n}: it never runs on a vCPU outside its filter", S[n]["bad"] == 0,
                 f"{S[n]['bad']} of {S[n]['calls']}")
sys.exit(checks.report())
