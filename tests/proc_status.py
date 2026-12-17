"""The status records of process-aware callbacks and filters (Callback.status, ProcFilter.status,
Hook.status, Panda.proc_status), on a guest.

Run: panda-python tests/proc_status.py <dir>/busybox-<arch>.json [--smp N] [--broken mismatch]

On a busybox test machine with osi_isf (the kernel's ISF next to it):
- before any provider loads, a procname= callback, its filter and a hook under a filter are
  pending with no_provider, and so is the provider record;
- a type the engine can't filter is refused with type_unfilterable, and an unfiltered callback
  is active;
- once osi and osi_isf load (before the kernel runs), they are pending with provider_pairing,
  from osi_isf;
- once the guest runs, they are active (the hook too), and the callback has run in its process;
- a disabled callback or hook is disabled, and active again once enabled;
- a mask whose filter was removed is unavailable with filter_removed;
- Panda.proc_status lists the provider, each filter and each filtered callback and hook.
--broken mismatch: osi_isf gets an ISF from another build of the kernel (its banner differs):
once the guest runs, the callback and its filter are unavailable with isf_mismatch, from
osi_isf, and the reason says the ISF is not this kernel's.
"""
import argparse
import base64
import json
import lzma
import os
import sys
import tempfile

PANDA_TEST = dict(area="proc", tier="guest", fixture="testmachine",
                  arches=["x86_64", "i386", "aarch64", "arm", "riscv64", "mipsel", "mips",
                          "mips64el", "mips64", "ppc", "ppc64", "ppc64le", "loongarch64"],
                  plugins=["osi", "osi_isf"], variants=dict(smp=dict(values=[2], default=2)),
                  args=["{fixture}", "--smp", "1"])   # --smp 1 where the machine boots one CPU

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "programs"))
import testlib  # noqa: E402
from testmachine import Agent, Machine  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=2)
ap.add_argument("--broken", choices=["mismatch"])
opt = ap.parse_args()

m = Machine(opt.image, smp=opt.smp)
args = m.image["extra_args"]
kernel = args[args.index("-kernel") + 1]
isf = os.path.join(os.path.dirname(kernel), f"cosi.{os.path.basename(kernel).rsplit('.', 1)[1]}.json.xz")
panda = m.panda()
agent = Agent(panda)
checks = testlib.Checks(panda.arch_name)


def mismatched(isf):
    with lzma.open(isf, "rt") as f:
        d = json.load(f)
    b = base64.b64decode(d["symbols"]["linux_banner"]["constant_data"]).replace(b"(nix@nix)", b"(ps@other)", 1)
    d["symbols"]["linux_banner"]["constant_data"] = base64.b64encode(b).decode()
    out = os.path.join(tempfile.mkdtemp(prefix="proc_status-"), "mismatch.json")
    with open(out, "w") as f:
        json.dump(d, f)
    return out


def rec(st):
    return (st.state, st.code, st.source)


S = {"hits": 0}


@panda.cb_before_block_exec(procname="true")
def cb(cpu, tb):
    S["hits"] += 1


@panda.cb_asid_changed
def unfiltered(cpu, old, new):
    return False


pf = panda.proc_filter_add(name="sh")
hk = panda.hook(0x1000, kernel=False, proc_filter=pf)(lambda cpu, tb, h: None)   # never reached
S["noprov"] = (rec(cb.status), rec(pf.status), rec(panda.proc_status()[0]))
S["hook_noprov"] = rec(hk.status)
S["noprov_reason"] = cb.status.reason
try:
    panda.cb_asid_changed(lambda cpu, o, n: False, name="bad", proc_filter=pf)
    S["unfilterable"] = "registered"
except ValueError as e:
    S["unfilterable"] = str(e)
S["unfiltered"] = rec(unfiltered.status)

panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_isf", {"isf": mismatched(isf) if opt.broken else isf})
S["pairing"] = (rec(cb.status), rec(pf.status))


@panda.queue_blocking
def drive():
    try:
        m.revert(panda, agent)
        for _ in range(3):     # osi_isf pairs, or finds it cannot, within a few tries
            agent.run("/bin/true; sh -c true")
        S["run"] = (rec(cb.status), rec(pf.status), rec(panda.proc_status()[0]))
        S["run_reason"] = cb.status.reason
        S["hook_run"] = rec(hk.status)
        S["list"] = [str(s) for s in panda.proc_status()]
        cb.disable()
        S["disabled"] = rec(cb.status)
        cb.enable()
        S["enabled"] = rec(cb.status)
        hk.disable()
        S["hook_disabled"] = rec(hk.status)
        hk.enable()
        S["hook_enabled"] = rec(hk.status)
        if opt.broken:          # no filter can be added now: 63 was never registered
            mask = 1 << 63
        else:
            gone = panda.proc_filter_add(name="nothing")
            mask = 1 << gone
            gone.remove()
        S["removed"] = rec(panda.proc_mask_status(mask))
    finally:
        panda.end_analysis()


panda.run()
print("PROCSTATUS", S, flush=True)
for line in S.get("list", []):
    print("  ", line)

pend = ("pending", "no_provider", "engine")
checks.check("no provider: callback, filter and provider pending (no_provider)",
             S["noprov"] == (pend, pend, pend) and "osi_isf" in S["noprov_reason"], S["noprov"])
checks.check("no provider: a hook under a filter is pending (no_provider)",
             S["hook_noprov"] == pend, S["hook_noprov"])
checks.check("a type that can't carry a filter: ValueError with type_unfilterable",
             "type_unfilterable" in S["unfilterable"], S["unfilterable"])
checks.check("an unfiltered callback is active", S["unfiltered"] == ("active", "none", "engine"), S["unfiltered"])
pairing = ("pending", "provider_pairing", "osi_isf")
checks.check("osi_isf loaded, kernel not run: pending (provider_pairing, osi_isf)",
             S["pairing"] == (pairing, pairing), S["pairing"])
if opt.broken:
    bad = ("unavailable", "isf_mismatch", "osi_isf")
    checks.check("ISF of another build: callback, filter and provider unavailable (isf_mismatch)",
                 S.get("run") == (bad, bad, bad) and "not this kernel's" in S.get("run_reason", ""),
                 (S.get("run"), S.get("run_reason")))
    checks.check("ISF of another build: the callback never ran", S["hits"] == 0, S["hits"])
else:
    act = ("active", "none", "osi_isf")
    checks.check("guest running: callback, filter and provider active (osi_isf)",
                 S.get("run") == (act, act, act), S.get("run"))
    checks.check("the procname= callback ran", S["hits"] > 0, S["hits"])
checks.check("disabled, then enabled", (S.get("disabled"), S.get("enabled")) ==
             (("disabled", "disabled", "engine"), S.get("run", (None,))[0]), (S.get("disabled"), S.get("enabled")))
checks.check("hook: as its filter while running; disabled, then enabled",
             (S.get("hook_run"), S.get("hook_disabled"), S.get("hook_enabled")) ==
             (S.get("run", (None, None))[1], ("disabled", "disabled", "pandare2"), S.get("run", (None, None))[1]),
             (S.get("hook_run"), S.get("hook_disabled"), S.get("hook_enabled")))
checks.check("a mask whose filter was removed: unavailable (filter_removed)",
             S.get("removed") == ("unavailable", "filter_removed", "engine"), S.get("removed"))
lst = S.get("list", [])
checks.check("proc_status lists the provider, both filters, the filtered callback and the hook",
             len(lst) == 5 and lst[0].startswith("process provider:")
             and sum(s.startswith("filter ") for s in lst) == 2 and "callback before_block_exec" in lst[3]
             and lst[4].startswith("hook 0x1000:"), lst)
sys.exit(checks.report())
