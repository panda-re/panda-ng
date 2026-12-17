"""pandare2's procname= and pid= callback filters, on the engine's process filters.

Run: panda-python tests/procname_cb.py <dir>/busybox-<arch>.json [--smp N] [--runs R]

On a busybox test machine with osi_isf (the kernel's ISF next to it), two before_block_exec
callbacks are filtered: one with procname="pfcbname", registered before run() (before the machine
exists and before osi_isf is paired with the kernel), and one with pid= the hypercall agent's pid, registered while the guest
runs. A copy of fastcov (tests/programs/fastcov_<arch>.S) runs as pfcbname, directly and through
an exec from a shell, while copies under another name (pfcbother) and a shell loop run at the same
time (on the other vCPU with --smp 2). Checks, with osi's current process as the reference:
- the procname callback runs in user mode only in pfcbname, the pid callback only in the agent
  (osi's current process); in kernel mode each runs only while its vCPU's mask has its filter
  (proc_filter_mask: asking osi at every kernel block would make the callbacks slow enough that,
  with both vCPUs in a filtered process at once, the guest crawls on the GIL);
- with 2 vCPUs nothing runs for the other vCPU's process (the same checks, per call: the engine
  checks the callback's filter before the call);
- each pfcbname process's first user block is the program's entry point: the callback was on
  before the program's first instruction, also after an exec from a shell into the name;
- every pfcbname run was seen, and the pid callback saw the agent's user code (while the agent
  runs /bin/true three times; it is deleted before the pfcbname runs);
- disable_callback holds a filtered callback off while its process runs (by_name2, the first
  run), and enable_callback turns it back on;
- procname= and pid= without a process provider register, their filters pending, a callback
  type the engine can't filter raises ValueError, and a second callback with the same procname
  shares the first one's filter, which stays until the last callback on it is deleted;
- procname= with proc_filter= (by_union: procname="pfcbname" and a filter on "pfcbother",
  enabled for one run of each, one after the other) runs where either matches: in user mode only in pfcbname or pfcbother, and in both; its handle's
  proc_filter has both ids, and setting proc_filter to the other filter alone releases its share
  of the procname filter.
--smp 1 for the machines that boot one CPU (mips). --keep-pid keeps the pid= callback through the
runs, so both vCPUs are often in a filtered process at once.
"""
import argparse
import base64
import os
import struct
import sys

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
ap.add_argument("--runs", type=int, default=4)
ap.add_argument("--keep-pid", action="store_true")
opt = ap.parse_args()

m = Machine(opt.image, smp=opt.smp)
args = m.image["extra_args"]
kernel = args[args.index("-kernel") + 1]
isf = os.path.join(os.path.dirname(kernel), f"cosi.{os.path.basename(kernel).rsplit('.', 1)[1]}.json.xz")
panda = m.panda()
agent = Agent(panda)
arch = panda.arch_name
ffi = panda.ffi
prog = agent_key(m.image)
checks = testlib.Checks(arch)
elf = base64.b64decode(fastcov_programs.PROGRAMS[prog])
ENTRY = struct.unpack_from(("<" if elf[5] == 1 else ">") + ("Q" if elf[4] == 2 else "I"), elf, 24)[0]

errs = {}
for kw in ({"procname": "pfcbname"}, {"pid": 1}):
    try:
        panda.cb_before_block_exec(name="noprov", **kw)(lambda cpu, tb: None)
        errs[str(kw)] = "registered"
    except RuntimeError as e:
        errs[str(kw)] = str(e)
errs["status"] = panda.proc_filter_status()[0]
panda.delete_callback("noprov")
checks.check("no provider: procname=/pid= register, their filters pending (status -ENODEV)",
             errs == {"{'procname': 'pfcbname'}": "registered", "{'pid': 1}": "registered", "status": -19}, errs)

panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_isf", {"isf": isf})
osi = panda.plugins["osi"]

try:
    panda.cb_asid_changed(name="unsupported", procname="pfcbname")(lambda cpu, old, new: False)
    unsup = "registered"
except ValueError as e:
    unsup = str(e)
checks.check("a callback type the engine can't filter: procname= raises ValueError",
             "procname=/pid= are for" in unsup and not panda._pf, (unsup, list(panda._pf)))

S = {"name": {"user": 0, "kernel": 0, "kswitch": 0, "leak": [], "cpus": set()},
     "pid": {"user": 0, "kernel": 0, "kswitch": 0, "leak": [], "cpus": set()},
     "union": {"user": 0, "kernel": 0, "kswitch": 0, "leak": [], "cpus": set(), "names": set()},
     "firsts": {}, "agent": None, "both": 0}


def truth(cpu):
    p = osi.get_current_process(cpu)
    if p == ffi.NULL:
        return None
    return (p.pid, p.create_time, ffi.string(p.name).decode(errors="replace") if p.name != ffi.NULL else "")


def kernel(which, cpu):
    """Count a kernel-mode call (True) after checking the vCPU's mask has the callback's filter."""
    if not panda.in_kernel_mode(cpu):
        return False
    s = S[which]
    s["cpus"].add(cpu.cpu_index)
    s["kernel"] += 1
    mask = FID.get(which)   # by_pid's: set just after its registration
    if mask is not None and not panda.proc_filter_mask(cpu) & mask:
        s["kswitch"] += 1
    return True


def seen(which, cpu, ok, key):
    s = S[which]
    s["cpus"].add(cpu.cpu_index)
    s["user"] += 1
    if not ok and len(s["leak"]) < 20:
        s["leak"].append((cpu.cpu_index, key, hex(panda.arch.get_pc(cpu))))


FID = {}


@panda.cb_before_block_exec(procname="pfcbname")
def by_name(cpu, tb):
    if kernel("name", cpu):
        return
    key = truth(cpu)
    seen("name", cpu, key is not None and key[2] == "pfcbname", key)
    if key and key[2] == "pfcbname":
        S["firsts"].setdefault(key[:2], panda.arch.get_pc(cpu))


# the same procname again: shares by_name's engine filter
@panda.cb_before_block_exec(procname=["pfcbname"])
def by_name2(cpu, tb):
    S["both"] += 1


def by_pid(cpu, tb):
    if kernel("pid", cpu):
        return
    key = truth(cpu)
    seen("pid", cpu, key is not None and key[0] == S["agent"], key)


checks.check("one engine filter per distinct procname", len(panda._pf) == 1, list(panda._pf))
FID["name"] = 1 << panda._pf[("name", ("pfcbname",))].fid

# procname= and proc_filter= together: either matches
PF_OTHER = panda.proc_filter_add(name="pfcbother")


@panda.cb_before_block_exec(procname="pfcbname", proc_filter=PF_OTHER, enabled=False)
def by_union(cpu, tb):
    if kernel("union", cpu):
        return
    key = truth(cpu)
    ok = key is not None and key[2] in ("pfcbname", "pfcbother")
    seen("union", cpu, ok, key)
    if ok:
        S["union"]["names"].add(key[2])


FID["union"] = FID["name"] | 1 << PF_OTHER
S["union_ids"] = sorted(by_union.proc_filter)
S["union_ids_want"] = sorted([PF_OTHER, panda._pf[("name", ("pfcbname",))].fid])
checks.check("procname= with proc_filter= shares the procname filter (no second one)",
             len(panda._pf) == 1, list(panda._pf))


@panda.hypercall(testlib.MAGIC)
def hypercall(cpu):     # fastcov's own hypercalls: nothing to answer
    S["hc"] = S.get("hc", 0) + 1


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    for path in ("/tmp/pfcbname", "/tmp/pfcbother"):
        agent.put(path, elf)
    rc, out = agent.run("echo $PPID")
    S["agent"] = int(out.split()[-1])
    panda.cb_before_block_exec(name="by_pid", pid=S["agent"])(by_pid)
    FID["pid"] = 1 << panda._pf[("pid", S["agent"])].fid
    for _ in range(3):
        agent.run("/bin/true")
    # by_pid ends here: with it and by_name both in a process at once (the agent waiting in the
    # kernel on one vCPU, pfcbname on the other), both vCPUs enter Python for every block and the
    # guest crawls on the GIL. Deleting it also removes its filter.
    # (--keep-pid: deleted after the runs instead; the engine filters it before the call, so a
    # vCPU in another process doesn't take the GIL for it.)
    if not opt.keep_pid:
        panda.delete_callback("by_pid")
        S["pf_pid_gone"] = ("pid", S["agent"]) not in panda._pf
    # the loop stops at a file and is waited for: kill $! would end its shell but leave the
    # pfcbother it runs, still exiting when by_union is enabled below
    loop = "rm -f /tmp/pfcbstop; (while [ ! -e /tmp/pfcbstop ]; do /tmp/pfcbother; /bin/true; done) & "
    for i in range(opt.runs):
        if i == 0:      # by_name2 disabled by the user for the first run
            panda.disable_callback("by_name2")
            S["off"] = [S["both"], panda.is_callback_enabled("by_name2")]
        print("run", i, S["name"]["user"], S["pid"]["user"], flush=True)
        agent.run(loop + "/tmp/pfcbname; sh -c 'exec /tmp/pfcbname'; /tmp/pfcbname; touch /tmp/pfcbstop; wait $!")
        if i == 0:
            S["off"].append(S["both"])
            panda.enable_callback("by_name2")
            S["user_at_on"] = S["name"]["user"]
    # by_union runs for one run of each name, one after the other: with the shell loop of
    # pfcbother on the other vCPU, both vCPUs would be in its processes at once. The sleep keeps
    # the two apart too: sh execs its last command itself, so without it the shell becomes
    # pfcbother while pfcbname is still exiting on the other vCPU. With both vCPUs calling
    # by_union for every kernel block they contend for the GIL, and on x86_64 they can get slower
    # than the guest's timer tick and never leave the timer interrupt.
    by_union.enable()
    agent.run("/tmp/pfcbname; sleep 1; /tmp/pfcbother")
    by_union.disable()
    if opt.keep_pid:
        panda.delete_callback("by_pid")
        S["pf_pid_gone"] = ("pid", S["agent"]) not in panda._pf
    by_union.proc_filter = PF_OTHER         # releases its share of the procname filter
    S["union_after"] = (by_union.proc_filter, len(panda._pf))
    by_union.delete()
    S["pf_before"] = len(panda._pf)
    panda.delete_callback("by_name2")
    S["pf_shared"] = len(panda._pf)
    panda.delete_callback("by_name")
    S["pf_after"] = len(panda._pf)
    panda.end_analysis()


panda.run()
n, p = S["name"], S["pid"]
bad_first = {k: hex(v) for k, v in S["firsts"].items() if v != ENTRY}
print("PROCNAMECB", prog, f"smp={opt.smp} "
      f"name: user={n['user']} kernel={n['kernel']} kbad={n['kswitch']} leak={len(n['leak'])} cpus={sorted(n['cpus'])} "
      f"procs={len(S['firsts'])} badfirst={len(bad_first)} both={S['both']} "
      f"union: user={S['union']['user']} names={sorted(S['union']['names'])} "
      f"pid: user={p['user']} kernel={p['kernel']} kbad={p['kswitch']} leak={len(p['leak'])} cpus={sorted(p['cpus'])}",
      flush=True)
checks.check("procname=: user-mode blocks only in pfcbname (no other process, no other vCPU)",
             n["user"] > 0 and not n["leak"], (n["user"], n["leak"][:5]))
checks.check("pid=: user-mode blocks only in the agent (no other process, no other vCPU)",
             p["user"] > 0 and not p["leak"], (p["user"], p["leak"][:5]))
u = S["union"]
checks.check("kernel mode: each callback runs only while its vCPU's mask has its filter",
             n["kernel"] > 0 and not n["kswitch"] and not p["kswitch"] and not u["kswitch"],
             (n["kswitch"], p["kswitch"], u["kswitch"]))
checks.check("procname= + proc_filter=: user-mode blocks only in pfcbname or pfcbother, and in both",
             not u["leak"] and u["names"] == {"pfcbname", "pfcbother"}, (u["names"], u["leak"][:5]))
checks.check("procname= + proc_filter=: the handle's proc_filter has both ids",
             S["union_ids"] == S["union_ids_want"], (S["union_ids"], S["union_ids_want"]))
checks.check("setting proc_filter to the other filter alone releases the procname filter's share",
             S.get("union_after") == ((PF_OTHER,), 1), S.get("union_after"))
checks.check("every pfcbname run seen (direct and exec from a shell)", len(S["firsts"]) >= 3 * opt.runs,
             len(S["firsts"]))
checks.check("each pfcbname's first user block is its entry point (on before its first instruction)",
             not bad_first, (hex(ENTRY), bad_first))
checks.check("a second procname= callback on the same filter runs too, once enabled again",
             S["both"] >= n["user"] - S.get("user_at_on", 0) > 0, (S["both"], n["user"], S.get("user_at_on")))
checks.check("disable_callback holds a filtered callback off while its process runs",
             S.get("off", [0, 0, 0])[1:] == [False, S["off"][0]], S.get("off"))
checks.check("a shared filter stays until its last callback is deleted",
             (S.get("pf_pid_gone"), S.get("pf_before"), S.get("pf_shared"), S.get("pf_after")) == (True, 1, 1, 0),
             (S.get("pf_pid_gone"), S.get("pf_before"), S.get("pf_shared"), S.get("pf_after")))
sys.exit(checks.report())
