"""Process filters and renames without an exec: a name filter follows the process's name (its
thread group leader's comm) when the process renames itself.

Run: panda-python tests/proc_rename.py <dir>/busybox-<arch>.json [--smp N] [--fallback | --no-perf-comm]

On a busybox test machine with osi_isf (the kernel's ISF next to it), tests/programs/rename.c runs
as /tmp/pfrn_comm (writes pfrn_cnew to /proc/self/comm), /tmp/pfrn_prctl (prctl(PR_SET_NAME,
pfrn_pnew)) and /tmp/pfrn_thr (a thread names itself pfrn_tnew), each napping under both names,
while a shell loop runs on the other vCPU. Filters: the old names, the new names, the thread's
name, and the prefix pfrn_. Checks:
- before any name filter (no filter, then a pid filter only), renames run and osi_isf's rename
  hook is not in (osi_isf_report: task_change_hooks.rename); with a name filter it is (with the
  kernel's ISF); once the last name filter is removed, it takes itself out at the next rename;
- at every task switch and program start osi_isf reports, the vCPU's mask is exactly the filters
  that the current process satisfies, its name being its leader's comm (read from guest memory):
  a filter on the new name matches from the rename on, one on the old name no longer does, and a
  thread's own name changes nothing (the thread's filter never matches);
- with the rename hook, the mask of the renaming vCPU changes at the rename itself (in the
  kernel's rename function, before the process's next instruction);
- proc_filter_changed runs only for a change, chained per vCPU.
--fallback: the ISF without perf_event_comm, __set_task_comm and set_task_comm: no rename hook
(the renames capability unavailable), the engine reads the name again at every switch, and the
masks at switches are exact all the same.
--no-perf-comm: the ISF without perf_event_comm, so osi_isf hooks __set_task_comm (set_task_comm
before 3.18), where the new name is the argument, not yet in the task: the mask at the rename is
the new name's all the same.
--smp 1 for the machines that boot one CPU (mips).
"""
import argparse
import base64
import json
import lzma
import os
import sys
import tempfile
import threading

PANDA_TEST = dict(area="proc", tier="guest", fixture="testmachine",
                  arches=["x86_64", "i386", "aarch64", "arm", "riscv64", "mipsel", "mips",
                          "mips64el", "mips64", "ppc", "ppc64", "ppc64le", "loongarch64"],
                  plugins=["osi", "osi_isf"], variants=dict(smp=dict(values=[2], default=2)),
                  args=["{fixture}", "--smp", "1"])   # --smp 1 where the machine boots one CPU

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "programs"))
import testlib  # noqa: E402
import rename_programs  # noqa: E402
from testmachine import Agent, Machine, agent_key  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=2)
ap.add_argument("--runs", type=int, default=2)
ap.add_argument("--fallback", action="store_true")
ap.add_argument("--no-perf-comm", action="store_true")
opt = ap.parse_args()

m = Machine(opt.image, smp=opt.smp)
args = m.image["extra_args"]
kernel = args[args.index("-kernel") + 1]
isf = os.path.join(os.path.dirname(kernel), f"cosi.{os.path.basename(kernel).rsplit('.', 1)[1]}.json.xz")
with (lzma.open if isf.endswith(".xz") else open)(isf, "rt") as f:
    D = json.load(f)
COMM = D["user_types"]["task_struct"]["fields"]["comm"]["offset"]
RENAME_SYMS = ("perf_event_comm", "__set_task_comm", "set_task_comm")
if opt.fallback or opt.no_perf_comm:
    for k in (RENAME_SYMS if opt.fallback else RENAME_SYMS[:1]):
        D["symbols"].pop(k, None)
    isf = os.path.join(tempfile.mkdtemp(prefix="proc_rename-"), "norename.json")
    with open(isf, "w") as f:
        json.dump(D, f)

panda = m.panda()
agent = Agent(panda)
ffi = panda.ffi
prog = agent_key(m.image)
checks = testlib.Checks(panda.arch_name)
panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_isf", {"isf": isf})
osi = panda.plugins["osi"]


def report():
    return json.loads(ffi.string(panda.plugins["osi_isf"].osi_isf_report()).decode())


def hook_in():
    return report()["task_change_hooks"].get("rename")


PROGS = {"pfrn_comm": ("c", "pfrn_cnew"), "pfrn_prctl": ("p", "pfrn_pnew"), "pfrn_thr": ("t", "pfrn_tnew")}
# at a pre-write hook the task still has the old name: the rename's target is the new one
RENAMED = {"pfrn_comm": "pfrn_cnew", "pfrn_prctl": "pfrn_pnew"} if opt.no_perf_comm else {}
F = {}          # filter id -> (kind, names or pid)
S = {"checks": 0, "bad": [], "events": 0, "badev": [], "last": {}, "seen": set(), "at_rename": [],
     "thread_named": 0, "matchbad": 0, "lag": 0, "owed": {}, "ver": {}}
# F and the engine's filters change together under FL, and the callbacks compare under it: an
# engine callback that runs between proc_filter_add returning and F's update sees the new filter.
FL = threading.RLock()
# The filter sets F had (oldest first). A vCPU's mask was evaluated at its last switch, program
# start or refresh; a filter added or removed since reaches it before its next block (the change's
# refresh). Until then a callback may see the mask for an earlier set (a filter id removed and
# reused by the next add included). Such a mask is owed: the vCPU's next proc_filter_changed must be
# for the same process and exact (the refresh's), and no other callback may come first, else it was
# stale. The earlier set is one current since the vCPU's callback before last.
HIST = []


def leader_comm(cpu, p):
    try:
        b = bytes(panda.virtual_memory_read(cpu, p.taskd + COMM, 16))
    except ValueError:
        return None
    return b.split(b"\0")[0].decode(errors="replace")


def truth(cpu):
    p = osi.get_current_process(cpu)
    if p == ffi.NULL or not p.taskd:
        return None
    name = leader_comm(cpu, p)
    own = ffi.string(p.name).decode(errors="replace") if p.name != ffi.NULL else ""
    return None if name is None else (p.pid, p.create_time, name, own)


def expected(pid, name, filters=None):
    mask = 0
    for fid, (kind, v) in (F if filters is None else filters).items():
        mask |= (pid == v if kind == "pid" else name in v if kind == "name"
                 else any(name.startswith(w) for w in v)) << fid
    return mask


def add(kind, v, **kw):
    with FL:
        HIST.append(dict(F))
        fid = panda.proc_filter_add(**kw)
        F[fid] = (kind, v)
    return fid


def remove(fid):
    with FL:
        HIST.append(dict(F))
        panda.proc_filter_remove(fid)
        del F[fid]


def lagging(i, ident, mask, pid, name, change):
    """False if @mask is the current filters' for the process @ident (pid, start) named @name, or
    an earlier set's (owed: see HIST). Else the mismatch. A proc_filter_changed (@change) is checked
    only when it pays what is owed."""
    owed = S["owed"].pop(i, None)
    lo, prev = S["ver"].get(i, (0, 0))
    S["ver"][i] = (prev, len(HIST))
    want = expected(pid, name)
    if owed is not None and (owed != ident or not change or mask != want):
        return ("owed", i, owed, ident, name, hex(mask), hex(want))
    if change or mask == want:
        return False
    if any(mask == expected(pid, name, f) for f in HIST[lo:]):
        S["lag"] += 1
        S["owed"][i] = ident
        return False
    return (i, pid, name, hex(mask), hex(want))


@panda.cb_proc_filter_changed
def changed(cpu, old, new):
    i = cpu.cpu_index
    with FL:
        S["events"] += 1
        last = S["last"].get(i, 0)
        key = truth(cpu)
        at_rename = "rename_pcs" in S and panda.arch.get_pc(cpu) in S["rename_pcs"]
        name = (RENAMED.get(key[2], key[2]) if at_rename else key[2]) if key else None
        lag = False
        if "off" in S:      # the filters are going: the masks follow, unchecked here
            S["owed"].pop(i, None)
        elif key:
            lag = lagging(i, key[:2], new, key[0], name, True)
        if old == new or old != last or panda.proc_filter_mask(cpu) != new or lag:
            S["badev"].append((i, hex(old), hex(new), hex(last), lag))
        S["last"][i] = new
        if at_rename:
            S["at_rename"].append((name, hex(old), hex(new), new == expected(key[0], name) if key else False))


@panda.ppp("osi", "on_task_change")
def task_change(cpu):
    with FL:
        task_change_locked(cpu)


def task_change_locked(cpu):
    if not F or "off" in S:
        return
    key = truth(cpu)
    if key is None:
        return
    pid, start, name, own = key
    mask = panda.proc_filter_mask(cpu)
    lag = lagging(cpu.cpu_index, (pid, start), mask, pid, name, False)
    S["checks"] += 1
    if name.startswith("pfrn_"):
        S["seen"].add(name)
    if own == "pfrn_tnew" and name == "pfrn_thr":
        S["thread_named"] += 1
    if lag and len(S["bad"]) < 20:
        S["bad"].append(lag + (own,))
    if any(panda.proc_filter_match(cpu, f) != bool(mask >> f & 1) for f in F):
        S["matchbad"] += 1


def run_all(n=1):
    loop = "(while :; do /bin/true; done) & "
    cmd = "; ".join(f"/tmp/{p} {mode} {new}" for p, (mode, new) in PROGS.items())
    for _ in range(n):
        rc, out = agent.run(loop + cmd + "; echo rc=$?; kill $!")
    return out


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    elf = base64.b64decode(rename_programs.PROGRAMS[prog])
    for p in PROGS:
        agent.put("/tmp/" + p, elf)
    _, out = agent.run("grep -E ' (perf_event_comm|__set_task_comm|set_task_comm)$' /proc/kallsyms; echo $PPID")
    lines = out.decode().split("\n")
    S["kallsyms"] = {l.split()[2]: int(l.split()[0], 16) for l in lines if len(l.split()) == 3}
    agent_pid = int([l for l in lines if l.strip()][-1])
    # no name filter: no rename hook, without filters and with a pid filter only
    run_all()
    S["hook_none"] = hook_in()
    pid_f = add("pid", agent_pid, pid=agent_pid)
    run_all()
    S["hook_pid"] = hook_in()
    remove(pid_f)
    # the name filters
    S["rename_pcs"] = set(S["kallsyms"].values())
    add("name", ["pfrn_comm", "pfrn_prctl", "pfrn_thr"], name="pfrn_comm,pfrn_prctl,pfrn_thr")
    add("name", ["pfrn_cnew", "pfrn_pnew"], name="pfrn_cnew,pfrn_pnew")
    add("name", ["pfrn_tnew"], name="pfrn_tnew")
    add("prefix", ["pfrn_"], prefix="pfrn_")
    S["out"] = run_all(opt.runs).decode(errors="replace")[-200:]
    S["hook_named"] = hook_in()
    S["renames_cap"] = report()["capabilities"].get("renames", {}).get("strategy")
    # the last name filter removed: the hook takes itself out at the next rename
    S["off"] = True
    for fid in list(F):
        remove(fid)
    run_all()
    S["hook_after"] = hook_in()
    panda.end_analysis()


panda.run()
print("PROCRENAME", prog, f"smp={opt.smp} fallback={opt.fallback} no_perf_comm={opt.no_perf_comm} checks={S['checks']} bad={len(S['bad'])} "
      f"events={S['events']} badev={len(S['badev'])} lag={S['lag']} owed={len(S['owed'])} seen={sorted(S['seen'])} thread_named={S['thread_named']} "
      f"at_rename={S['at_rename'][:8]} hooks none/pid/named/after={S['hook_none']}/{S['hook_pid']}/"
      f"{S['hook_named']}/{S['hook_after']} cap={S['renames_cap']} kallsyms={sorted(S['kallsyms'])}", flush=True)
checks.check("the programs ran to the end", "rc=0" in S["out"], S["out"])
checks.check("no name filter (none, then a pid filter): no rename hook",
             S["hook_none"] is False and S["hook_pid"] is False, (S["hook_none"], S["hook_pid"]))
if opt.fallback:
    checks.check("no rename symbol: renames unavailable, no hook with name filters",
                 S["renames_cap"] is None and S["hook_named"] is False, (S["renames_cap"], S["hook_named"]))
else:
    checks.check("with a name filter: the rename hook is in", S["hook_named"] is True and S["renames_cap"],
                 (S["hook_named"], S["renames_cap"]))
    if opt.no_perf_comm:
        checks.check("no perf_event_comm: the hook is on (__)set_task_comm",
                     "set_task_comm" in (S["renames_cap"] or ""), S["renames_cap"])
    checks.check("the last name filter removed: the hook took itself out at the next rename",
                 S["hook_after"] is False, S["hook_after"])
    ats = [a for a in S["at_rename"] if a[0] in ("pfrn_cnew", "pfrn_pnew")]
    checks.check("the renaming vCPU's mask changed at the rename itself, to the new name's",
                 len(ats) >= 2 * opt.runs and all(a[3] for a in ats), S["at_rename"][:8])
checks.check("every switch and program start: mask exact for the leader's name",
             S["checks"] > 0 and not S["bad"], S["bad"][:5])
checks.check("every program seen under its old and new name",
             {"pfrn_comm", "pfrn_cnew", "pfrn_prctl", "pfrn_pnew", "pfrn_thr"} <= S["seen"], sorted(S["seen"]))
checks.check("a thread's own name: seen, changes nothing (the leader's name matches, the thread's never)",
             S["thread_named"] > 0 and "pfrn_tnew" not in S["seen"], (S["thread_named"], sorted(S["seen"])))
checks.check("proc_filter_match agrees with the mask", S["matchbad"] == 0, S["matchbad"])
checks.check("proc_filter_changed: only changes, chained per vCPU", S["events"] > 0 and not S["badev"],
             (S["events"], S["badev"][:5]))
sys.exit(checks.report())
