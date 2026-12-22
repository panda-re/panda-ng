"""The task locator (panda/task-locator.h) and linux_task, its Linux implementation.

Run: panda-python tests/task_locator.py <dir>/busybox-<arch>.json [--os linux|windows|unset]
(an image from tests/mkbusybox.py; the machine is tests/testmachine.py's, its kernelinfo the
kernel's osi.<arch>.config next to it)

--os linux (the default): syscalls2 and osi_linux load linux_task (each requires it). Only one
locator is registered, linux_task. At each getpid return of COUNT shells, on MIPS
panda_task_current is the running task's thread_info, whose first word is the task osi_linux
reports; elsewhere it is 0 (no current_task there yet). Panda.get_id (panda_current_task_id)
is that task on MIPS and the ASID elsewhere; after the unload it is the ASID everywhere. The kernel text scan ran once (MIPS), or
never (x86_64, aarch64: no scan). Then linux_task is unloaded: no locator, panda_task_current 0,
and syscalls2 still reports every getpid return (pairing on the call key).

--os windows (x86_64) or unset: linux_task refuses to load (panda_load_plugin is false) and
registers nothing, and the guest runs; with windows, syscalls2 refuses to load too, and
Panda.load_plugin raises ValueError for it. With no locator Panda.get_id is the ASID.
"""
import argparse
import json
import os
import sys
import time

from testlib import Checks, progress
from testmachine import Agent, Machine

PANDA_TEST = dict(area="syscalls", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "mipsel", "mips", "mips64el"],
                  plugins=["linux_task", "osi", "osi_linux", "syscalls2"], timeout=900)

COUNT = 20
ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--os", choices=["linux", "windows", "unset"], default="linux")
opt = ap.parse_args()

with open(opt.image) as f:
    image = json.load(f)
mips = image["arch"].startswith("mips")
m = Machine(opt.image, append="" if mips else "nokaslr")
C = Checks(m.arch)


def locator_name(panda):
    n = panda.libpanda.panda_task_locator_name()
    return None if n == panda.ffi.NULL else panda.ffi.string(n).decode()


def plugin_loaded(panda, name):
    return panda.libpanda.panda_get_plugin_by_name(name.encode()) != panda.ffi.NULL


if opt.os != "linux":
    panda = m.panda(os_version="windows-64-7sp1" if opt.os == "windows" else "")
    agent = Agent(panda)
    refused = None
    if opt.os == "windows":
        try:
            panda.load_plugin("syscalls2", {"load-info": False})
        except ValueError as e:
            refused = str(e)
    panda.load_plugin("cskeleton")          # the engine is set up, with no Linux
    if opt.os == "windows":
        path = panda.libpanda.panda_plugin_path(b"syscalls2")
        sc2_loaded = path != panda.ffi.NULL and panda.libpanda.panda_load_plugin(path, b"syscalls2")
    path = panda.libpanda.panda_plugin_path(b"linux_task")
    loaded = path != panda.ffi.NULL and panda.libpanda.panda_load_plugin(path, b"linux_task")
    out = {}

    @panda.queue_blocking
    def drive():
        m.revert(panda, agent)
        out["run"] = agent.run("echo ok")
        cpu = panda.get_cpu()
        out["current"] = panda.libpanda.panda_task_current(cpu)
        out["id"] = (panda.get_id(cpu), panda.current_asid(cpu))
        out["name"] = locator_name(panda)
        out["lt"] = plugin_loaded(panda, "linux_task")
        out["sc2"] = plugin_loaded(panda, "syscalls2")
        panda.end_analysis()

    panda.run()
    C.check("linux_task refuses to load", path != panda.ffi.NULL and not loaded)
    C.check("no locator is registered", "name" in out and out["name"] is None, out.get("name"))
    C.check("panda_task_current is 0", out.get("current") == 0, out.get("current"))
    C.check("linux_task is not loaded", out.get("lt") is False)
    C.check("get_id is the ASID", "id" in out and out["id"][0] == out["id"][1], out.get("id"))
    if opt.os == "windows":
        C.check("load_plugin raises for syscalls2, naming the OS",
                refused is not None and "windows-64-7sp1" in refused, refused)
        C.check("syscalls2 itself refuses to load", not sc2_loaded and out.get("sc2") is False)
    C.check("the guest ran", out.get("run", (None,))[0] == 0, out.get("run"))
    sys.exit(C.report(f"TASK_LOCATOR arch={m.arch} os={opt.os}"))

args = image["extra_args"]
kernel = args[args.index("-kernel") + 1]
kconf = os.path.join(os.path.dirname(kernel), "osi." + kernel.rsplit(".", 1)[1] + ".config")
if not os.path.isfile(kconf):
    print(f"SKIP: no kernelinfo {kconf}")
    sys.exit(0)
with open(kconf) as f:
    group = next(l.strip()[1:-1] for l in f if l.startswith("["))

panda = m.panda()
agent = Agent(panda)
panda.load_plugin("syscalls2", {"load-info": False})
panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_linux", {"kconf_file": kconf, "kconf_group": group})
st = {"phase": None}
seen = {"on": [], "off": []}    # on: (guest pid, osi pid, osi taskd, current, *current); off: pid
ids = {"on": [], "off": []}     # (get_id, current, asid) at the same returns
wsize = 8 if m.arch in ("mips64", "mips64el") else 4


@panda.ppp("syscalls2", "on_sys_getpid_return")
def getpid_return(cpu, pc):
    ph = st["phase"]
    if ph is None:
        return
    ret = panda.arch.get_retval(cpu, convention="syscall")
    cur = panda.libpanda.panda_task_current(cpu)
    tid = (panda.get_id(cpu), cur, panda.current_asid(cpu))
    if ph == "off":
        ids["off"].append(tid)
        seen["off"].append((ret, cur))
        return
    proc = panda.plugins["osi"].get_current_process(cpu)
    name = panda.ffi.string(proc.name).decode(errors="replace") \
        if proc != panda.ffi.NULL and proc.name != panda.ffi.NULL else ""
    if name != "sh":
        return
    first = None
    if cur:
        try:
            first = int.from_bytes(panda.virtual_memory_read(cpu, cur, wsize),
                                   "big" if m.arch in ("mips", "mips64") else "little")
        except ValueError:
            pass
    seen["on"].append((ret, proc.pid, proc.taskd, cur, first))
    ids["on"].append(tid)


out = {}


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    out["name"] = locator_name(panda)
    progress("shells, linux_task loaded")
    st["phase"] = "on"
    out["run"] = agent.run(f"i=0; while [ $i -lt {COUNT} ]; do sh -c 'echo $$'; i=$((i+1)); done")
    st["phase"] = None
    out["scans"] = panda.plugins["linux_task"].linux_task_scans()
    panda.unload_plugin("linux_task")       # done later, by the main loop
    t = time.monotonic()
    while plugin_loaded(panda, "linux_task") and time.monotonic() - t < 60:
        time.sleep(0.05)
    out["gone"] = not plugin_loaded(panda, "linux_task")
    out["name_after"] = locator_name(panda)
    progress("shells, linux_task unloaded")
    st["phase"] = "off"
    out["run2"] = agent.run(f"i=0; while [ $i -lt {COUNT} ]; do sh -c 'echo $$'; i=$((i+1)); done")
    st["phase"] = None
    panda.end_analysis()


panda.run()
on, off = seen["on"], seen["off"]
pids = {int(l) for l in out.get("run", (None, b""))[1].decode(errors="replace").split() if l.isdigit()}
pids2 = {int(l) for l in out.get("run2", (None, b""))[1].decode(errors="replace").split() if l.isdigit()}
print(f"on: {len(on)} sh getpid returns, first {on[:2]}; off: {len(off)}; scans {out.get('scans')}")
C.check("the shells ran", out.get("run", (None,))[0] == 0 and len(pids) == COUNT, len(pids))
C.check("linux_task is the registered locator", out.get("name") == "linux_task", out.get("name"))
C.check("osi_linux's pid is the guest's at each sh getpid",
        len(on) >= COUNT and all(x[0] == x[1] for x in on), len(on))
if mips:
    C.check("panda_task_current is the thread_info of osi's current task",
            all(x[3] and x[4] == x[2] for x in on), [x for x in on if not (x[3] and x[4] == x[2])][:3])
    C.check("the kernel text was scanned once", out.get("scans") == 1, out.get("scans"))
    C.check("get_id is panda_task_current (the task, not the ASID)",
            ids["on"] and all(x[0] == x[1] != 0 for x in ids["on"]),
            [x for x in ids["on"] if not x[0] == x[1] != 0][:3])
else:
    C.check("panda_task_current is 0 (no current_task here)", all(x[3] == 0 for x in on))
    C.check("no kernel text scan", out.get("scans") == 0, out.get("scans"))
    C.check("get_id is the ASID (no current_task here)",
            ids["on"] and all(x[0] == x[2] for x in ids["on"]), [x for x in ids["on"] if x[0] != x[2]][:3])
C.check("linux_task unloaded", out.get("gone"))
C.check("no locator after the unload", out.get("name_after") is None, out.get("name_after"))
C.check("syscalls2 reports each getpid return after the unload, panda_task_current 0",
        out.get("run2", (None,))[0] == 0 and {x[0] for x in off} >= pids2 and len(pids2) == COUNT
        and all(x[1] == 0 for x in off), (len(off), len(pids2)))
C.check("get_id is the ASID after the unload", ids["off"] and all(x[0] == x[2] for x in ids["off"]),
        [x for x in ids["off"] if x[0] != x[2]][:3])
sys.exit(C.report(f"TASK_LOCATOR arch={m.arch} os=linux"))
