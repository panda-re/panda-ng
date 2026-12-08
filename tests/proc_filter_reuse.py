"""A process filter's id reused from a vCPU callback (expected to fail today).

Run: panda-python tests/proc_filter_reuse.py <dir>/busybox-<arch>.json [--smp N]

On a busybox test machine with osi_isf as the process provider: a pid filter A on the test
agent's own process. In a vCPU callback (before_block_exec) that runs while A matches the vCPU's
process, A is removed and a name filter B on a name no process has is added. B gets A's id (the
lowest free one). Checks, still in that callback and then at the vCPU's next block:
- B's id is A's (the reuse this test is about);
- proc_filter_match(cpu, B) is false and B's bit is not in proc_filter_mask(cpu): no process is
  named that, so a filtered callback or hook on B must not run here. Removing and adding refresh
  the vCPUs' masks asynchronously (async_run_on_cpu), so this vCPU still has A's bit, which now
  reads as B's. Fails today;
- at the next block the refresh has run and the bit is clear (the transient ends).
"""
import argparse

import testlib
from testmachine import Agent, Machine

PANDA_TEST = dict(area="proc", tier="guest", arches=["x86_64", "aarch64"], fixture="testmachine",
                  variants=dict(smp=[1, 2]),
                  xfail=[dict(when=dict(), reason="a removed filter's id is reused at once while "
                              "the vCPUs' masks still have its bit")])

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
opt = ap.parse_args()

m = Machine(opt.image, smp=opt.smp)
args = m.image["extra_args"]
kernel = args[args.index("-kernel") + 1]
isf = f"{kernel.rsplit('/', 1)[0]}/cosi.{kernel.rsplit('/', 1)[1].rsplit('.', 1)[1]}.json.xz"
panda = m.panda()
agent = Agent(panda)
checks = testlib.Checks(panda.arch_name)
panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_isf", {"isf": isf})

S = {"a": None, "b": None, "match": None, "mask": None, "next": None, "fired": 0}
NONAME = "pf-nobody-xyzq"


@panda.cb_before_block_exec(enabled=False)
def bbe(cpu, tb):
    if S["b"] is None:
        if S["a"] is None or not panda.proc_filter_match(cpu, S["a"]):
            return
        # in the agent's process (A matches): replace A by B on this vCPU's thread
        S["fired"] += 1
        panda.proc_filter_remove(S["a"])
        S["b"] = panda.proc_filter_add(name=NONAME)
        S["match"] = panda.proc_filter_match(cpu, S["b"])
        S["mask"] = panda.proc_filter_mask(cpu)
        S["cpu"] = cpu.cpu_index
        return
    if cpu.cpu_index == S["cpu"] and S["next"] is None:
        S["next"] = panda.proc_filter_match(cpu, S["b"])
        panda.disable_callback("bbe")


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    rc, out = agent.run("echo $PPID")
    pid = int(out.split()[-1])
    S["a"] = panda.proc_filter_add(pid=pid)
    agent.run("true")
    panda.enable_callback("bbe")
    for _ in range(20):
        agent.run("i=0; while [ $i -lt 200 ]; do i=$((i+1)); done")
        if S["next"] is not None:
            break
    panda.disable_callback("bbe")
    panda.end_analysis()


panda.run()
print("PFREUSE", {k: (hex(v) if k == "mask" and v is not None else v) for k, v in S.items()},
      flush=True)
checks.check("the callback ran in the agent's process (filter A matched)", S["fired"] == 1, S)
checks.check("the removed filter's id is reused by the next add", S["b"] == S["a"], S)
checks.check("in that callback, the new filter does not match a process it does not name",
             S["match"] is False and S["mask"] is not None and not (S["mask"] >> (S["b"] or 0)) & 1,
             S)
checks.check("at the vCPU's next block, it does not match either", S["next"] is False, S)
raise SystemExit(checks.report())
