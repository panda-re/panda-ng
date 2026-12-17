"""Callbacks with a process filter (proc_filter=): the dispatcher skips them on a
vCPU whose current process satisfies none of their filters.

Run: panda-python tests/cb_proc_filter.py <dir>/busybox-<arch>.json [--smp N] [--runs R]

On a busybox test machine with osi_isf (the kernel's ISF next to it): two process filters, by the
names of two copies of fastcov (pfcbname, pfcbother), and two Python before_block_exec callbacks,
each registered with one of them (proc_filter=). The copies run in turn, while a shell loop
runs on the other vCPU. Checks:
- each callback runs, and only on a vCPU whose filter mask (panda.proc_filter_mask) has its
  filter: never in the other copy, the shell loop, or the kernel threads;
- the workload finishes within 300 s (a filtered block callback does not stall a guest with more
  vCPUs; a stalled guest fails the test instead of hanging it);
- a callback type the dispatcher does not filter refuses a filter (ValueError), at registration
  and on the handle; a deleted handle refuses one (RuntimeError);
- then: a filter removed (ProcFilter.remove) while its callback is registered stops that callback
  and is cleared from it; filters beyond
  the 64th are refused (-ENOSPC); unloading osi_isf (the provider) with filters and filtered
  callbacks registered does not crash, and the callbacks stop (no process satisfies a filter).
--smp 1 for the machines that boot one CPU (mips).
"""
import argparse
import base64
import os
import sys
import time

PANDA_TEST = dict(area="proc", tier="guest", fixture="testmachine",
                  arches=["x86_64", "i386", "aarch64", "arm", "riscv64", "mipsel", "mips",
                          "mips64el", "mips64", "ppc", "ppc64", "ppc64le", "loongarch64"],
                  plugins=["osi", "osi_isf"], variants=dict(smp=dict(values=[2], default=2)),
                  args=["{fixture}", "--smp", "1"])   # --smp 1 where the machine boots one CPU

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

H = {}
for n in NAMES:
    @panda.cb_before_block_exec(name=n, proc_filter=FID[n])
    def blocks(cpu, tb, n=n):
        s = S[n]
        s["calls"] += 1
        s["cpus"].add(cpu.cpu_index)
        M["last"] = panda.proc_filter_mask(cpu)
        if not M["last"] & (1 << FID[n]):
            s["bad"] += 1
    H[n] = blocks
checks.check("each handle holds its filter", all(H[n].proc_filter == (FID[n],) for n in NAMES),
             {n: H[n].proc_filter for n in NAMES})


def refusal(f, exc):
    try:
        f()
        return "accepted"
    except exc as e:
        return str(e)


@panda.cb_after_machine_init
def unfilterable(cpu):
    pass


refused = refusal(lambda: panda.cb_after_machine_init(lambda cpu: None, name="unfilterable2",
                                                      proc_filter=FID["pfcbname"]), ValueError)
checks.check("an unsupported callback type refuses a filter at registration", "not supported" in refused, refused)
refused = refusal(lambda: setattr(unfilterable, "proc_filter", FID["pfcbname"]), ValueError)
checks.check("an unsupported callback type refuses a filter on its handle", "not supported" in refused, refused)


@panda.cb_before_block_exec
def gone(cpu, tb):
    pass


gone.delete()
refused = refusal(lambda: setattr(gone, "proc_filter", FID["pfcbname"]), RuntimeError)
checks.check("a deleted handle refuses a filter (RuntimeError)", "deleted" in refused, refused)


@panda.hypercall(testlib.MAGIC)
def hc(cpu):
    pass


elf = base64.b64decode(fastcov_programs.PROGRAMS[agent_key(m.image)])
W = ("i=0; while [ $i -lt 3000 ]; do i=$((i+1)); done & "
     f"j=0; while [ $j -lt {opt.runs} ]; do /tmp/pfcbname; /tmp/pfcbother; j=$((j+1)); done; wait")
T = {}
E = {}
M = {}


@panda.queue_blocking
def drive():
    # a stalled guest fails the test (agent.run raises TimeoutError) instead of hanging it
    try:
        m.revert(panda, agent)
        for n in NAMES:
            agent.put("/tmp/" + n, elf)
        t = time.monotonic()
        agent.run(W, timeout=300)
        T["run"] = time.monotonic() - t
        once = "/tmp/pfcbname; /tmp/pfcbother"
        # a filter removed while a callback uses it: that callback no longer runs
        FID["pfcbother"].remove()
        E["removed"] = {n: S[n]["calls"] for n in NAMES}
        E["cleared"] = (H["pfcbother"].proc_filter, H["pfcbother"].enabled)
        agent.run(once, timeout=120)
        E["after_remove"] = {n: S[n]["calls"] for n in NAMES}
        # more than PANDA_PROC_FILTER_MAX (64) filters: the 64th registered one is the last
        extra = []
        try:
            for i in range(65):
                extra.append(panda.proc_filter_add(name=f"pfnone{i}"))
        except RuntimeError as e:
            E["full"] = (len(extra), str(e))
        for f in extra:
            panda.proc_filter_remove(f)
        # the provider unloads with filters and filtered callbacks registered: no process satisfies
        # them any more, so the callbacks stop; the guest keeps running
        panda.unload_plugin("osi_isf")
        agent.run("true", timeout=120)
        E["unloaded"] = {n: S[n]["calls"] for n in NAMES}
        agent.run(once, timeout=120)
        E["after_unload"] = {n: S[n]["calls"] for n in NAMES}
        E["mask_after_unload"] = M.get("last")
    except Exception as e:
        E["error"] = repr(e)
    panda.end_analysis()


panda.run()
print("CBPF", agent_key(m.image), f"smp={opt.smp}", "run=%.2fs" % T.get("run", -1),
      {n: {"calls": S[n]["calls"], "bad": S[n]["bad"], "cpus": sorted(S[n]["cpus"])} for n in NAMES},
      flush=True)
checks.check("no error in the driver", "error" not in E, E.get("error"))
checks.check("the workload finishes", "run" in T, T)
print("CBPF-EDGE", E, flush=True)
checks.check("a removed filter's callback no longer runs (the other still does)",
             E.get("after_remove", {}).get("pfcbother") == E.get("removed", {}).get("pfcbother")
             and E["after_remove"]["pfcbname"] > E["removed"]["pfcbname"], E)
checks.check("a removed filter is cleared from its callback, which is disabled",
             E.get("cleared") == (None, False), E.get("cleared"))
checks.check("more than 64 filters: -ENOSPC after the 64th", E.get("full", (0, ""))[0] == 64 - (len(NAMES) - 1)
             and "No space" in E["full"][1], E.get("full"))
checks.check("the provider unloaded: no crash, the filtered callbacks stop",
             "after_unload" in E and E["after_unload"] == E["unloaded"], E)
for n in NAMES:
    checks.check(f"{n}: the filtered callback runs", S[n]["calls"] > 0, S[n]["calls"])
    checks.check(f"{n}: it never runs on a vCPU outside its filter", S[n]["bad"] == 0,
                 f"{S[n]['bad']} of {S[n]['calls']}")
sys.exit(checks.report())
