"""Teardown of pandare2's Hook handles that own a procname= filter, in each order.

Run: panda-python tests/hook_teardown.py <dir>/busybox-<arch>.json [--smp N] --end stop|end|unload

On a busybox test machine with osi_isf (the kernel's ISF next to it): one static program
(tests/programs/fastcov_<arch>.S) at /tmp/tdprog, run through the links /tmp/tda and /tmp/tdb.
User-mode hooks at its entry point, with procname= filters the handles own:
- a procname="tda" hook hits in tda and not in tdb;
- delete() of the only hook on a filter: no error, and the filter is removed;
- delete() of one of two hooks and a callback on the same filter: the filter stays until the last
  of them goes, and the others keep running;
- the filter removed (proc_filter_remove) while its hook is live: the hook is disabled with no
  filter; delete() then does nothing more, and a new hook with that procname gets a new filter;
- left live to the end: two hooks and a callback sharing one procname filter, and a hook whose
  proc_filter= is the filter a callback owns.
--end says how the run ends with those still live: stop (stop_run, as when the guest shuts down),
end (end_analysis), or unload (unload_plugin("hooks") first: every hook handle is deleted and
releases its filters, the callbacks keep theirs; then stop_run). In each, run() returns without an
error, every handle is deleted, and every filter made for procname= has been removed from the
engine.
--smp 1 for the machines that boot one CPU (mips).
"""
import argparse
import base64
import os
import struct
import sys
import traceback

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
ap.add_argument("--end", choices=("stop", "end", "unload"), default="stop")
opt = ap.parse_args()

m = Machine(opt.image, smp=opt.smp)
args = m.image["extra_args"]
kernel = args[args.index("-kernel") + 1]
isf = os.path.join(os.path.dirname(kernel), f"cosi.{os.path.basename(kernel).rsplit('.', 1)[1]}.json.xz")
panda = m.panda()
agent = Agent(panda)
checks = testlib.Checks(panda.arch_name)

elf = base64.b64decode(fastcov_programs.PROGRAMS[agent_key(m.image)])
assert elf[:4] == b"\x7fELF"
end = "<" if elf[5] == 1 else ">"
entry = struct.unpack_from(end + ("Q" if elf[4] == 2 else "I"), elf, 24)[0]

panda.load_plugin("hooks")
panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_isf", {"isf": isf})
HITS = {}
E = {"errors": []}
FIDS = set()        # every filter made for procname=


def counter(key):
    HITS[key] = 0

    def fn(*a):
        HITS[key] += 1
    return fn


def hook(key, **kw):
    h = panda.hook(entry, kernel=False, **kw)(counter(key))
    FIDS.update(h.proc_filter or ())
    return h


def has(name):
    return ("name", (name,)) in panda._pf


def step(name, fn):
    try:
        E[name] = fn()
    except Exception:
        E["errors"].append((name, traceback.format_exc(limit=4)))


@panda.hypercall(testlib.MAGIC)
def hypercall(cpu):     # fastcov's own hypercalls
    pass


LIVE = []


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    agent.put("/tmp/tdprog", elf)
    agent.run("for n in tda tdb tdc tdd; do ln -sf /tmp/tdprog /tmp/$n; done")

    def delta(keys, cmd):
        before = {k: HITS[k] for k in keys}
        agent.run(cmd)
        return {k: HITS[k] - before[k] for k in keys}

    # live to the end: two hooks and a callback on one procname filter
    A1, A2 = hook("a1", procname="tda"), hook("a2", procname="tda")

    @panda.cb_before_block_exec(procname="tda")
    def acb(cpu, tb):
        pass
    LIVE.extend([A1, A2, acb])
    step("filtered", lambda: (delta(["a1"], "/tmp/tdb"), delta(["a1", "a2"], "/tmp/tda"),
                              A1.proc_filter == A2.proc_filter == acb.proc_filter))

    # delete() of the only hook on a filter
    def only():
        D = hook("d", procname="tdb")
        own = D.proc_filter
        D.delete()
        return (D.deleted, has("tdb"), own is not None, delta(["d"], "/tmp/tdb"))
    step("delete_only", only)

    # delete() of one of two hooks and a callback on one filter
    def shared():
        S1, S2 = hook("s1", procname="tdc"), hook("s2", procname="tdc")

        @panda.cb_before_block_exec(procname="tdc")
        def scb(cpu, tb):
            pass
        S1.delete()
        r = [has("tdc"), panda._pf[("name", ("tdc",))].refs]
        scb.delete()
        r += [has("tdc"), panda._pf[("name", ("tdc",))].refs, delta(["s1", "s2"], "/tmp/tdc")]
        S2.delete()
        r += [has("tdc")]
        return r
    step("delete_shared", shared)

    # the filter removed while its hook is live, then delete()
    def removed():
        F = hook("f", procname="tdd")
        fid = F.proc_filter[0]
        panda.proc_filter_remove(fid)
        r = [F.enabled, F.proc_filter, has("tdd"), delta(["f"], "/tmp/tdd")]
        F.delete()
        G = hook("g", procname="tdd")
        r += [F.deleted, has("tdd"), panda._pf[("name", ("tdd",))].refs, delta(["g"], "/tmp/tdd")]
        G.delete()
        return r
    step("removed_live", removed)

    # live to the end: a hook on the filter a callback owns (proc_filter=, not its own)
    @panda.cb_before_block_exec(procname="tdb")
    def bcb(cpu, tb):
        pass
    B = hook("b", proc_filter=bcb.proc_filter)
    FIDS.update(bcb.proc_filter)
    LIVE.extend([B, bcb])
    step("borrowed", lambda: delta(["b"], "/tmp/tdb"))

    if opt.end == "unload":
        def unload():
            panda.unload_plugin("hooks")
            r = [h.deleted for h in (A1, A2, B)] + [panda.hook_list == [], has("tda"),
                                                   has("tdb"), acb.enabled, bcb.enabled]
            agent.run("/tmp/tda; /tmp/tdb")
            return r
        step("unload", unload)
    if opt.end == "end":
        panda.end_analysis()
    else:
        panda.stop_run()


try:
    panda.run()
    ran = "ok"
except Exception:
    ran = traceback.format_exc(limit=6)
print("HOOKTEARDOWN", panda.arch_name, opt.end, E, HITS, flush=True)
for name, tb in E["errors"]:
    print(f"error in {name}:\n{tb}", flush=True)
g = E.get
checks.check("no error in the steps", not E["errors"], [n for n, _ in E["errors"]])
checks.check("procname= hooks: hits only in their process",
             g("filtered") is not None and g("filtered")[0] == {"a1": 0}
             and min(g("filtered")[1].values()) > 0 and g("filtered")[2], g("filtered"))
checks.check("delete() of the only hook on a filter: no error, the filter removed",
             g("delete_only") == (True, False, True, {"d": 0}), g("delete_only"))
checks.check("delete() with the filter shared: it stays until the last user goes",
             g("delete_shared") is not None and g("delete_shared")[:4] == [True, 2, True, 1]
             and g("delete_shared")[4]["s1"] == 0 and g("delete_shared")[4]["s2"] > 0
             and g("delete_shared")[5] is False, g("delete_shared"))
checks.check("filter removed while its hook is live: disabled, delete() fine, a new filter after",
             g("removed_live") is not None and g("removed_live")[:4] == [False, None, False, {"f": 0}]
             and g("removed_live")[4:7] == [True, True, 1] and g("removed_live")[7]["g"] > 0,
             g("removed_live"))
checks.check("a hook on a callback's filter hits", (g("borrowed") or {}).get("b", 0) > 0, g("borrowed"))
if opt.end == "unload":
    checks.check("unload_plugin('hooks'): every hook deleted, the callbacks keep their filters",
                 g("unload") == [True, True, True, True, True, True, True, True], g("unload"))
checks.check(f"--end {opt.end}: run() returns without an error", ran == "ok", ran)
checks.check("after run(): every handle deleted, no procname filter left",
             all(h.deleted for h in LIVE) and not panda.hook_list and not panda._pf,
             ([h for h in LIVE if not h.deleted], panda.hook_list, panda._pf))
left = sorted(f for f in FIDS if panda.libpanda.panda_proc_filter_remove(f) == 0)
checks.check("after run(): the engine has none of those filters", not left, (sorted(FIDS), left))
sys.exit(checks.report())
