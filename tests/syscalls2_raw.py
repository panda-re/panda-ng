"""syscalls2's raw tier delivers the engine's flags, and the context callbacks keep their values.

Run: panda-python tests/syscalls2_raw.py <dir>/busybox-<arch>.json   (an image from
tests/mkbusybox.py; the machine is tests/testmachine.py's)

sc2_probe (mode=check) subscribes on_all_sys_enter2 and on_all_sys_return2, with
on_all_sys_return_raw alongside. A workload runs: programs started with execve, a sleep stopped
and continued (the kernel restarts its nanosleep), and a burst of reads and writes. Once the probe
has unloaded, its counts show:
- the raw tier delivers a successful execve's end, flagged ENDED (no return value), and never to
  on_all_sys_return2;
- it delivers RESTART for the restarted sleep;
- its call is the one syscalls2_current_call names, with the same flags, at every return;
- each on_all_sys_return2 context equals the on_all_sys_enter2 context of the same call (number,
  asid, return address, arguments, profile), though the return's is built at the return from the
  engine's record.
"""
import argparse
import json
import os
import sys
import tempfile

from testlib import Checks
from testmachine import Agent, Machine

PANDA_TEST = dict(area="syscalls", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "riscv32", "riscv64", "mipsel", "mips", "mips64el",
                          "mips64", "ppc", "ppc64", "ppc64le", "loongarch64"],
                  plugins=["syscalls2", "sc2_probe"], timeout=600)

ap = argparse.ArgumentParser()
ap.add_argument("image")
opt = ap.parse_args()

m = Machine(opt.image)
panda = m.panda()
arch = m.arch
C = Checks(arch)
agent = Agent(panda)
out = os.path.join(tempfile.mkdtemp(prefix="sc2raw-"), "counts.json")

panda.load_plugin("syscalls2", {"load-info": True})
panda.load_plugin("sc2_probe", {"mode": "check", "out": out})

# a sleep in nanosleep, stopped and continued: the kernel restarts the call
WORK = ("sleep 2 & p=$!; sleep 1; kill -STOP $p; kill -CONT $p; wait $p; "
        "dd if=/dev/zero of=/dev/null bs=1 count=200 2>/dev/null; "
        "for i in 1 2 3; do cat /proc/version > /dev/null; ls /nonexist 2>/dev/null; done; true")


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    agent.run(WORK)
    panda.unload_plugin("sc2_probe")
    agent.run("true")
    panda.end_analysis()


panda.run()
with open(out) as f:
    n = json.load(f)
print("counts", n)
C.check("a successful execve ends, flagged ENDED, on the raw tier", n["ended_execve"] > 0, n)
C.check("on_all_sys_return2 sees no ENDED call", n["r2_after_end"] == 0, n)
C.check("the stopped sleep is restarted: RESTART on the raw tier", n["restart"] > 0, n)
C.check("the raw call is syscalls2_current_call's, with its flags",
        n["raw_ret"] > 300 and n["raw_bad"] == 0, n)
C.check("every return2 context equals its entry's", n["cmp"] > 300 and n["bad"] == 0, n)
sys.exit(C.report(f"SYSCALLS2_RAW arch={arch}"))
