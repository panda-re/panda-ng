"""osi_linux's current process on a test machine, against the guest's own getpid and getppid.

Run: panda-python tests/osi_linux_busybox.py <dir>/busybox-<arch>.json   (an image from
tests/mkbusybox.py; the machine is tests/testmachine.py's, its kernelinfo the kernel's
osi.<arch>.config next to it)

COUNT shells each print their pid and their parent's (`sh -c 'echo $$ $PPID'`). At each getpid and
getppid return the guest's return value is the truth: osi_linux's current process has that pid (or
ppid), and its name is sh. Each shell is a new process, so osi_linux follows COUNT different pids.
On mips osi_linux finds the current task through kernelsp[cpu], read when asked, and does not load
hw_proc_id (checked in the process's mappings).
"""
import argparse
import json
import os
import sys

from testlib import Checks, progress
from testmachine import Agent, Machine

# Not mips64 (big-endian): there osi_linux asserts reading a task's group leader.
PANDA_TEST = dict(area="osi", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "mipsel", "mips", "mips64el"],
                  plugins=["osi", "osi_linux", "syscalls2"], timeout=900)

COUNT = 50
ap = argparse.ArgumentParser()
ap.add_argument("image")
opt = ap.parse_args()

with open(opt.image) as f:
    image = json.load(f)
args = image["extra_args"]
kernel = args[args.index("-kernel") + 1]
kconf = os.path.join(os.path.dirname(kernel), "osi." + kernel.rsplit(".", 1)[1] + ".config")
if not os.path.isfile(kconf):
    print(f"SKIP: no kernelinfo {kconf}")
    sys.exit(0)
with open(kconf) as f:
    group = next(l.strip()[1:-1] for l in f if l.startswith("["))

# kernelinfo holds the kernel's link-time addresses: x86_64 and aarch64 kernels randomize theirs
m = Machine(opt.image, append="" if image["arch"].startswith("mips") else "nokaslr")
panda = m.panda()
arch = m.arch
C = Checks(arch)
agent = Agent(panda)

panda.load_plugin("syscalls2", {"load-info": False})
panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_linux", {"kconf_file": kconf, "kconf_group": group})
st = {"on": False}
seen = {"getpid": [], "getppid": []}       # (guest's value, osi's pid or ppid, osi's name)


def record(kind, cpu):
    if not st["on"]:
        return
    ret = panda.arch.get_retval(cpu, convention="syscall")
    proc = panda.plugins["osi"].get_current_process(cpu)
    if proc == panda.ffi.NULL:
        seen[kind].append((ret, None, None))
        return
    name = panda.ffi.string(proc.name).decode(errors="replace") if proc.name != panda.ffi.NULL else ""
    seen[kind].append((ret, proc.pid if kind == "getpid" else proc.ppid, name))


@panda.ppp("syscalls2", "on_sys_getpid_return")
def getpid_return(cpu, pc):
    record("getpid", cpu)


@panda.ppp("syscalls2", "on_sys_getppid_return")
def getppid_return(cpu, pc):
    record("getppid", cpu)


out = {}


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    progress("shells")
    st["on"] = True
    out["run"] = agent.run(f"i=0; while [ $i -lt {COUNT} ]; do sh -c 'echo $$ $PPID'; i=$((i+1)); done")
    st["on"] = False
    panda.end_analysis()


panda.run()
with open("/proc/self/maps") as f:
    maps = f.read()
code, text = out.get("run", (None, b""))
lines = [l.split() for l in text.decode(errors="replace").splitlines() if l.strip()]
pids = {int(l[0]) for l in lines if len(l) == 2}
sh = lambda r: [x for x in seen[r] if x[2] == "sh"]
for k in ("getpid", "getppid"):
    bad = [x for x in sh(k) if x[0] != x[1]]
    print(f"{k}: {len(seen[k])} returns, {len(sh(k))} in sh, {len(bad)} wrong; first {seen[k][:3]} bad {bad[:3]}")
C.check("the shells ran", code == 0 and len(pids) == COUNT, (code, len(pids)))
C.check("osi_linux answers at every getpid and getppid return",
        all(x[1] is not None for k in seen for x in seen[k]) and len(seen["getpid"]) > 0,
        {k: sum(x[1] is None for x in seen[k]) for k in seen})
C.check("osi_linux's pid is the guest's at each sh getpid, for every shell",
        all(x[0] == x[1] for x in sh("getpid")) and {x[0] for x in sh("getpid")} >= pids,
        (len(sh("getpid")), len(pids)))
C.check("osi_linux's ppid is the guest's at each sh getppid",
        len(sh("getppid")) >= COUNT and all(x[0] == x[1] for x in sh("getppid")), len(sh("getppid")))
C.check("hw_proc_id is not loaded", "libpanda-hw_proc_id" not in maps)
sys.exit(C.report(f"OSI_LINUX_BUSYBOX arch={arch}"))
