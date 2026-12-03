"""The hooks plugin's process filters: struct hook's proc_mask and proc, pandare2's
panda.hook(..., proc_filter=, procname=, pid=).

Run: panda-python tests/hooks_proc.py <dir>/busybox-<arch>.json [--smp N] [--runs R]

On a busybox test machine with osi_isf (the kernel's ISF next to it): one static program
(tests/programs/fastcov_<arch>.S) at /tmp/hkprog, run R times through each of two links, /tmp/hka
and /tmp/hkb, so two processes with different names run the same code at the same address, while
a shell loop runs on the other vCPU. User-mode hooks at the program's entry point (its first
instruction, once per run):
- before a process provider is loaded: a hook with procname= is refused (RuntimeError; the
  plugin's add_hook returns -ENODEV and says why), and an unfiltered hook added then still fires;
- unfiltered (added before and after the provider): hits in each of the R hka and R hkb
  processes, the same per process for both;
- procname="hka" (a filter the hook owns): hits only in hka processes, as many in each as the
  unfiltered hook;
- proc_filter=<id of a pid filter for the first hkb process>, added at that process's program
  start (osi_isf's on_osi_isf_program, before its first instruction): hits only in that process,
  as many as the unfiltered hook; the later hkb runs have other pids.
A hit's process is osi's current process (pid, name). Every program at that address counts for
the unfiltered hooks (busybox may run code there too): only hka's and hkb's hits are compared.
Hits are compared per process with the unfiltered hook's, not with R: an instruction that faults
(a TLB refill on mips) runs again, and its hooks with it.
--smp 1 for the machines that boot one CPU (mips).
"""
import argparse
import base64
import os
import struct
import sys
from collections import Counter

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "programs"))
import testlib  # noqa: E402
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
HITS = {k: [] for k in ("early", "name", "pid", "all")}
S = {"hkb": None, "pidf": None}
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


# No provider yet: a filtered hook is refused, an unfiltered one is added.
try:
    panda.hook(entry, kernel=False, procname="hka")(counter("name"))
    noprov = "added"
except RuntimeError as e:
    noprov = str(e)
checks.check("no provider: a hook with procname= is refused", "No such device" in noprov, noprov)
panda.hook(entry, kernel=False)(counter("early"))

panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_isf", {"isf": isf})
osi = panda.plugins["osi"]
panda.hook(entry, kernel=False, procname="hka")(counter("name"))
panda.hook(entry, kernel=False)(counter("all"))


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
    panda.end_analysis()


panda.run()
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
checks.check("pid filter (by id): only the first hkb's process, as often as unfiltered",
             S["hkb"] is not None and set(p for p, _ in HITS["pid"]) == {S["hkb"]}
             and len(HITS["pid"]) == per["all"][S["hkb"]], (S["hkb"], HITS["pid"][:5], per["all"].get(S["hkb"])))
sys.exit(checks.report())
