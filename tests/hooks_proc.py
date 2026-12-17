"""The hooks plugin's process filters: struct hook's proc_mask and proc, pandare2's
panda.hook(..., proc_filter=, procname=, pid=).

Run: panda-python tests/hooks_proc.py <dir>/busybox-<arch>.json [--smp N] [--runs R]

On a busybox test machine with osi_isf (the kernel's ISF next to it): one static program
(tests/programs/fastcov_<arch>.S) at /tmp/hkprog, run R times through each of two links, /tmp/hka
and /tmp/hkb, so two processes with different names run the same code at the same address, while
a shell loop runs on the other vCPU. User-mode hooks at the program's entry point (its first
instruction, once per run):
- before a process provider is loaded: a hook with procname= is added, its filter pending, and
  once osi_isf has loaded it fires as the one added after the provider does; an unfiltered hook
  added then fires too;
- unfiltered (added before and after the provider): hits in each of the R hka and R hkb
  processes, the same per process for both;
- procname="hka" (a filter the hook owns): hits only in hka processes, as many in each as the
  unfiltered hook;
- proc_filter=<id of a pid filter for the first hkb process>, added at that process's program
  start (osi_isf's on_osi_isf_program, before its first instruction): hits only in that process,
  as many as the unfiltered hook; the later hkb runs have other pids.
- proc_filter=[two filter ids] (by name hka, by name hkb): hits in both programs' processes;
- the Hook handle panda.hook returns, after those runs: its proc_filter set to an id, then to None;
  disable() (no hits), enable() (hits again, filter kept); a procname= hook's proc_filter is the
  filter made for it, and replacing it releases that filter; ProcFilter.remove() clears the
  filter from a hook and disables it; a hook that disables itself in its function is enabled
  again by enable(); delete() stops it and enable() then raises RuntimeError. Hooks added in a
  loop each keep their own handle.
- then: removing one of those filters leaves the hook with the other; unloading osi_isf (the
  provider) does not crash, the filtered hooks stop and the unfiltered ones go on.
A hit's process is osi's current process (pid, name). Every program at that address counts for
the unfiltered hooks (busybox may run code there too): only hka's and hkb's hits are compared.
Hits are compared per process with the unfiltered hook's, not with R: an instruction that faults
(a TLB refill on mips) runs again, and its hooks with it.
--smp 1 for the machines that boot one CPU (MIPS without an MT SMP kernel).
"""
import argparse
import base64
import os
import struct
import sys
from collections import Counter

PANDA_TEST = dict(area="proc", tier="guest", fixture="testmachine",
                  arches=["x86_64", "i386", "aarch64", "arm", "riscv64", "mipsel", "mips",
                          "mips64el", "mips64", "ppc", "ppc64", "ppc64le", "loongarch64"],
                  plugins=["osi", "osi_isf"], variants=dict(smp=dict(values=[2], default=2)),
                  args=["{fixture}", "--smp", "1"])   # --smp 1 where the machine boots one CPU

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "programs"))
import testlib  # noqa: E402
import pandare2  # noqa: E402
import fastcov_programs  # noqa: E402
from testmachine import Agent, Machine, agent_key  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=2)
ap.add_argument("--runs", type=int, default=3)
opt = ap.parse_args()
R = opt.runs

m = Machine(opt.image, smp=opt.smp)
args = m.image["extra_args"]
kernel = args[args.index("-kernel") + 1]
isf = os.path.join(os.path.dirname(kernel), f"cosi.{os.path.basename(kernel).rsplit('.', 1)[1]}.json.xz")
panda = m.panda()
agent = Agent(panda)
ffi = panda.ffi
prog = agent_key(m.image)
checks = testlib.Checks(panda.arch_name)

elf = base64.b64decode(fastcov_programs.PROGRAMS[prog])
assert elf[:4] == b"\x7fELF"
end = "<" if elf[5] == 1 else ">"
entry = struct.unpack_from(end + ("Q" if elf[4] == 2 else "I"), elf, 24)[0]

panda.load_plugin("hooks")
HITS = {k: [] for k in ("early", "pend", "name", "pid", "all", "multi", "handle", "hproc", "hrm",
                        "once", "loop0", "loop1")}
S = {"hkb": None, "pidf": None}
E = {}
osi = None


def proc(cpu):
    p = osi.get_current_process(cpu) if osi is not None else ffi.NULL
    if p == ffi.NULL:
        return (-1, "?")
    return (p.pid, ffi.string(p.name).decode(errors="replace") if p.name != ffi.NULL else "")


def counter(key):
    def fn(cpu, tb, h):
        HITS[key].append(proc(cpu))
    return fn


# No provider yet: a filtered hook is added (its filter pending), and so is an unfiltered one.
try:
    panda.hook(entry, kernel=False, procname="hka")(counter("pend"))
    noprov = "added"
except RuntimeError as e:
    noprov = str(e)
checks.check("no provider: a hook with procname= is added, its filter pending",
             noprov == "added" and panda.proc_filter_status()[0] == -19, (noprov, panda.proc_filter_status()))
panda.hook(entry, kernel=False)(counter("early"))

panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_isf", {"isf": isf})
osi = panda.plugins["osi"]
panda.hook(entry, kernel=False, procname="hka")(counter("name"))
panda.hook(entry, kernel=False)(counter("all"))
FAB = [panda.proc_filter_add(name="hka"), panda.proc_filter_add(name="hkb")]
panda.hook(entry, kernel=False, proc_filter=FAB)(counter("multi"))
H = panda.hook(entry, kernel=False)(counter("handle"))
LOOP = [panda.hook(entry, kernel=False, proc_filter=FAB[i])(counter(f"loop{i}")) for i in range(2)]
handle_ok = (isinstance(H, pandare2.Hook) and H.enabled and H.proc_filter is None and H.addr == entry
             and LOOP[0] is not LOOP[1] and LOOP[1].proc_filter == (FAB[1],))


@panda.hook(entry, kernel=False, enabled=False)
def once(cpu, tb, h):
    HITS["once"].append(proc(cpu))
    h.enabled = False       # the plugin's copy: removed at this hit


@panda.ppp("osi_isf", "on_osi_isf_program")
def program(cpu, p):
    # the program start of the first hkb: a pid filter for it, and a hook by that filter's id
    if S["hkb"] is None and p.name != ffi.NULL and ffi.string(p.name) == b"hkb":
        S["hkb"] = p.pid
        S["pidf"] = panda.proc_filter_add(pid=p.pid)
        panda.hook(entry, kernel=False, proc_filter=S["pidf"])(counter("pid"))


@panda.hypercall(testlib.MAGIC)
def hypercall(cpu):     # fastcov's own hypercalls
    pass


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    agent.put("/tmp/hkprog", elf)
    agent.run("ln -sf /tmp/hkprog /tmp/hka; ln -sf /tmp/hkprog /tmp/hkb")
    loop = "(while :; do /bin/true; done) & "
    agent.run(loop + "i=0; while [ $i -lt %d ]; do /tmp/hka; /tmp/hkb; i=$((i+1)); done; kill $!" % R)
    E["main"] = {k: len(v) for k, v in HITS.items()}

    def names(key, cmd="/tmp/hka; /tmp/hkb"):
        n = len(HITS[key])
        agent.run(cmd)
        return sorted(set(x[1] for x in HITS[key][n:] if x[1] in ("hka", "hkb")))
    # the handle: filters set later, disable/enable, delete
    H.proc_filter = FAB[0]
    E["h_set"] = names("handle")
    H.disable()
    E["h_disabled"] = (names("handle"), H.enabled)
    H.enable()
    E["h_enabled"] = (names("handle"), H.enabled, H.proc_filter == (FAB[0],))
    H.proc_filter = None
    E["h_none"] = names("handle")
    # a procname= hook added while the guest runs: the handle owns its filter
    P = panda.hook(entry, kernel=False, procname="hkb")(counter("hproc"))
    own = P.proc_filter
    E["p_own"] = (names("hproc"), own is not None and len(own) == 1 and own[0] not in FAB)
    P.proc_filter = [FAB[0]]
    E["p_replaced"] = (names("hproc"), all(pf.fid != own[0] for pf in panda._pf.values()))
    # ProcFilter.remove() clears the filter from the hook, which is left disabled
    X = panda.proc_filter_add(name="hka")
    Q = panda.hook(entry, kernel=False, proc_filter=X)(counter("hrm"))
    E["q_before"] = names("hrm")
    X.remove()
    E["q_removed"] = (names("hrm"), Q.proc_filter, Q.enabled)
    # a hook that disables itself in its function; enable() adds it again
    E["once"] = [names("once", "/tmp/hka")]
    once.enable()
    E["once"] += [once.enabled, names("once", "/tmp/hka"), once.enabled]
    once.enable()
    E["once"] += [names("once", "/tmp/hka")]
    # delete
    H.delete()
    try:
        H.enable()
        E["h_deleted_enable"] = "no error"
    except RuntimeError:
        E["h_deleted_enable"] = "RuntimeError"
    E["h_deleted"] = (names("handle"), H.deleted, H.enabled)
    # a filter removed while a hook uses it: the hook keeps its other filter
    panda.proc_filter_remove(FAB[1])
    n = len(HITS["multi"])
    agent.run("/tmp/hka; /tmp/hkb")
    E["removed"] = [x[1] for x in HITS["multi"][n:]]
    # the provider unloads with filtered hooks registered: they stop, unfiltered hooks go on
    panda.unload_plugin("osi_isf")
    agent.run("true")
    before = {k: len(v) for k, v in HITS.items()}
    agent.run("/tmp/hka; /tmp/hkb")
    E["unloaded"] = {k: len(v) - before[k] for k, v in HITS.items()}
    panda.end_analysis()


panda.run()
main = E.get("main", {})
for k in HITS:
    HITS[k] = HITS[k][:main.get(k, len(HITS[k]))]
by = {k: Counter(n for _, n in v) for k, v in HITS.items()}
per = {k: Counter(p for p, n in v if n in ("hka", "hkb")) for k, v in HITS.items()}
names = {p: n for v in HITS.values() for p, n in v}
procs = {n: sorted(p for p in per["all"] if names[p] == n) for n in ("hka", "hkb")}
print("HOOKSPROC", prog, f"smp={opt.smp} entry={entry:#x} hkb={S['hkb']} pidf={S['pidf']} "
      + " ".join(f"{k}={dict(c)}" for k, c in by.items()), flush=True)
checks.check(f"unfiltered: hits in each of {R} hka and {R} hkb processes",
             len(procs["hka"]) == R and len(procs["hkb"]) == R, procs)
checks.check("unfiltered before and after the provider: the same hits per process", per["early"] == per["all"],
             (dict(per["early"]), dict(per["all"])))
want = Counter({p: c for p, c in per["all"].items() if names[p] == "hka"})
checks.check("procname='hka': only hka's processes, each as often as unfiltered",
             set(by["name"]) == {"hka"} and per["name"] == want, (dict(by["name"]), dict(per["name"]), dict(want)))
checks.check("procname='hka' added before the provider: the same hits, once it loaded",
             per["pend"] == want, (dict(per["pend"]), dict(want)))
checks.check("pid filter (by id): only the first hkb's process, as often as unfiltered",
             S["hkb"] is not None and set(p for p, _ in HITS["pid"]) == {S["hkb"]}
             and len(HITS["pid"]) == per["all"][S["hkb"]], (S["hkb"], HITS["pid"][:5], per["all"].get(S["hkb"])))
want = Counter({p: c for p, c in per["all"].items() if names[p] in ("hka", "hkb")})
checks.check("proc_filter=[hka filter, hkb filter]: both programs' processes, each as often as unfiltered",
             per["multi"] == want, (dict(per["multi"]), dict(want)))
print("HOOKSPROC-EDGE", E, flush=True)
g = E.get
checks.check("panda.hook returns a Hook handle for each hook, loops included", handle_ok)
checks.check("loop handles: each keeps its own filter",
             set(by["loop0"]) == {"hka"} and set(by["loop1"]) == {"hkb"}, (dict(by["loop0"]), dict(by["loop1"])))
checks.check("handle: proc_filter set to an id, then None", g("h_set") == ["hka"]
             and g("h_none") == ["hka", "hkb"], (g("h_set"), g("h_none")))
checks.check("handle: disable() stops it, enable() brings it back with its filter",
             g("h_disabled") == ([], False) and g("h_enabled") == (["hka"], True, True),
             (g("h_disabled"), g("h_enabled")))
checks.check("procname= hook: the handle owns the filter, and replacing it releases it",
             g("p_own") == (["hkb"], True) and g("p_replaced") == (["hka"], True),
             (g("p_own"), g("p_replaced")))
checks.check("ProcFilter.remove() clears the filter from a hook and disables it",
             g("q_before") == ["hka"] and g("q_removed") == ([], None, False), (g("q_before"), g("q_removed")))
checks.check("enabled=False: not added; a hook disabled in its function is added again by enable()",
             g("once") == [[], True, ["hka"], False, ["hka"]], g("once"))
checks.check("delete(): no more hits, and enable() raises RuntimeError",
             g("h_deleted") == ([], True, False) and g("h_deleted_enable") == "RuntimeError",
             (g("h_deleted"), g("h_deleted_enable")))
checks.check("a filter removed while a hook uses it: the hook keeps its other filter only",
             E.get("removed") is not None and set(E["removed"]) == {"hka"}, E.get("removed"))
u = E.get("unloaded", {})
checks.check("the provider unloaded: no crash, filtered hooks stop, unfiltered ones go on",
             u.get("all", 0) > 0 and u.get("early", 0) > 0 and u.get("name") == 0 and u.get("pend") == 0
             and u.get("multi") == 0, u)
sys.exit(checks.report())
