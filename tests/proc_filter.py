"""The engine's process filters (panda_proc_filter_*): per-vCPU masks against the guest's processes.

Run: panda-python tests/proc_filter.py <dir>/busybox-<arch>.json [--smp N]

On a busybox test machine with osi_isf (the kernel's ISF next to it), registers filters by name
(an exact name and a name of more than 15 characters), by name prefix, by pid (the agent's own),
and, while the program runs, by pid and by exact process (pid, start time) for a program that a
later process will replace at the same pid (pid_max lowered so that pids recycle). Copies of
fastcov (tests/programs/fastcov_<arch>.S) run under those names, directly and through an exec from
a shell, while a shell loop runs on the other vCPU. Checks:
- at every task switch and program start osi_isf reports (after it reported them to the engine;
  a vCPU's process changes only there), the vCPU's mask (panda.proc_filter_mask) is exactly the
  filters osi's current process (pid, start time, name) satisfies, so the mask a program's first
  user instruction runs with, also after an exec into a matching name, is exact; and in user mode,
  at fastcov's own hypercalls (x86_64, aarch64, riscv32, riscv64); proc_filter_match agrees with it. A
  switch into a process in the middle of its exec (new name, program start not reported yet) may
  still have the old program's mask if that process's program start makes it exact;
- proc_filter_changed runs only for a change, its old mask is the previous new mask of that vCPU,
  and its new mask is the current process's;
- the pid filter follows the pid into the next process, the exact-process filter does not;
- a filter added before any process provider (osi_isf) is loaded is kept, pending
  (proc_filter_status -ENODEV), and matches its program once osi_isf has loaded;
- proc_filter_status is 1 (the provider follows tasks) once the guest has run;
- a filter added before the machine exists (before panda.run()) registers and matches its program;
- then osi_isf (the provider) unloads with the filters registered: every mask becomes 0, through
  proc_filter_changed, proc_filter_status is -ENODEV, and a filter added then is kept, pending,
  with pandare2's warning that osi_isf was unloaded; loaded again, status is 1, the filters match
  again, and so does the one added while it was unloaded.
--smp 2 (tests/run's default) puts the shell loop on the other vCPU; the default is 1, as the MIPS
machines without an MT SMP kernel boot one CPU (tests/README.md, "Test machines").

--broken mismatch|nocurrent|noswitch: osi_isf gets a damaged ISF instead (linux_banner from
another build; no current-task symbol; no finish_task_switch). A filter added before the ISF is
paired is accepted (status 0, pending); once the guest has run, proc_filter_status is -EOPNOTSUPP
with a reason naming the missing piece, that filter never matched, and adding one fails. osi_isf
then unloads (status -ENODEV) and loads again with the kernel's own ISF: status is pending, then 1,
and that filter matches.

--startup unbound: a filter, and no process provider loaded. pandare2 cannot load osi_isf itself
(the test machine's image has no ISF): startup fails (EventsUnboundError), and its report names
the filter and what pandare2 was missing.
--startup autoload: as unbound, but pandare2 knows the ISF (the image's isf): it loads osi and
osi_isf at startup by itself, and the filter follows (status 1, proc_filter_changed fires).
"""
import argparse
import base64
import itertools
import os
import sys

PANDA_TEST = dict(area="proc", tier="guest", fixture="testmachine",
                  arches=["x86_64", "i386", "aarch64", "arm", "riscv64", "mipsel", "mips", "mips64el",
                          "mips64", "ppc", "ppc64", "ppc64le", "loongarch64"],
                  plugins=["osi", "osi_isf"], variants=dict(smp=dict(values=[1, 2], default=2)),
                  timeout=900)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "programs"))
import testlib  # noqa: E402
import fastcov_programs  # noqa: E402
from testmachine import Agent, Machine, agent_key  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
ap.add_argument("--runs", type=int, default=3)
ap.add_argument("--broken", choices=["mismatch", "nocurrent", "noswitch"])
ap.add_argument("--startup", choices=["unbound", "autoload"])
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

ENODEV = 19
if opt.startup:
    from pandare2 import EventsUnboundError
    if opt.startup == "autoload":
        panda.isf = isf         # as a generic= image with its ISF gives it
    A = {"fid": panda.proc_filter_add(name="sh,busybox"), "events": 0}
    A["before"] = panda.proc_filter_status()

    @panda.cb_proc_filter_changed
    def achanged(cpu, old, new):
        A["events"] += 1

    @panda.queue_blocking
    def adrive():
        m.revert(panda, agent)
        for _ in range(3):
            agent.run("sh -c true; busybox true")
        A["after"] = panda.proc_filter_status()
        A["loaded"] = sorted(p for p in ("osi", "osi_isf") if panda._plugin_loaded(p))
        panda.end_analysis()

    try:
        panda.run()
        A["error"] = None
    except EventsUnboundError as e:
        A["error"] = str(e)
    print("PROCFILTER-STARTUP", opt.startup, A, flush=True)
    checks.check("no provider: the filter is kept, pending (status -ENODEV)",
                 isinstance(A["fid"], int) and A["before"][0] == -ENODEV, (A["fid"], A["before"]))
    if opt.startup == "unbound":
        err = A["error"] or ""
        checks.check("still without a provider at startup: startup fails, naming the filter",
                     f"process filter {int(A['fid'])} (name sh,busybox) is pending" in err, err)
        checks.check("... and what pandare2 was missing to load osi_isf (the ISF)",
                     "no ISF for osi_isf" in err and "no generic= image was given" not in err, err)
    else:
        checks.check("pandare2 loaded osi and osi_isf at startup by itself",
                     A["error"] is None and A.get("loaded") == ["osi", "osi_isf"], (A["error"], A.get("loaded")))
        checks.check("... and the filter follows: status 1, proc_filter_changed fired",
                     A.get("after") == (1, None) and A["events"] > 0, (A.get("after"), A["events"]))
    sys.exit(checks.report())

# No provider yet: the filter is kept, pending, and follows once osi_isf (loaded below) registers.
P = {"id": panda.proc_filter_add(name="pfpend"), "wanted": panda._pf_wanted}
P["status"] = panda.proc_filter_status()
checks.check("no provider: proc_filter_add keeps the filter, pending (status -ENODEV)",
             isinstance(P["id"], int) and P["status"][0] == -ENODEV and P["wanted"] == "proc_filter_add", P)



def damaged(isf, how):
    import json
    import lzma
    import tempfile
    with (lzma.open if isf.endswith(".xz") else open)(isf, "rt") as f:
        d = json.load(f)
    syms = d["symbols"]
    if how == "mismatch":     # same version, another build: the banner differs
        b = base64.b64decode(syms["linux_banner"]["constant_data"]).replace(b"(nix@nix)", b"(pf@other)", 1)
        syms["linux_banner"]["constant_data"] = base64.b64encode(b).decode()
    for k in [k for k in syms if (how == "nocurrent" and k in ("pcpu_hot", "current_task", "__entry_task",
                                                              "__current"))
              or (how == "noswitch" and k.startswith("finish_task_switch"))]:
        del syms[k]
    out = os.path.join(tempfile.mkdtemp(prefix="proc_filter-"), how + ".json")
    with open(out, "w") as f:
        json.dump(d, f)
    return out


panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_isf", {"isf": damaged(isf, opt.broken) if opt.broken else isf})
osi = panda.plugins["osi"]

if opt.broken:
    EOPNOTSUPP = 95
    WHY = {"mismatch": "not this kernel's", "nocurrent": "current task", "noswitch": "finish_task_switch"}
    B = {"events": 0}

    @panda.cb_proc_filter_changed
    def bchanged(cpu, old, new):
        B["events"] += 1

    @panda.queue_blocking
    def bdrive():
        B["before"] = panda.proc_filter_status()
        try:
            B["fid"] = panda.proc_filter_add(name="sh,busybox,init")
        except RuntimeError as e:
            B["fid"] = str(e)
        m.revert(panda, agent)
        for _ in range(3):
            agent.run("sh -c true; busybox true")
        B["after"] = panda.proc_filter_status()
        try:
            B["late"] = panda.proc_filter_add(name="sh")
        except RuntimeError as e:
            B["late"] = str(e)
        # osi_isf unloads and loads again with the kernel's own ISF: the decision starts afresh
        # and the filter accepted while pending now follows
        n = B["pre"] = B["events"]
        panda.unload_plugin("osi_isf")
        agent.run("true")       # the unload is done in the main loop
        B["gone"] = panda.proc_filter_status()
        panda.load_plugin("osi_isf", {"isf": isf})
        B["reload"] = panda.proc_filter_status()
        for _ in range(3):
            agent.run("sh -c true; busybox true")
        B["back"] = panda.proc_filter_status()
        B["back_events"] = B["events"] - n
        panda.end_analysis()

    panda.run()
    print("PROCFILTER-BROKEN", opt.broken, B, flush=True)
    checks.check("before pairing: status pending, the filter accepted",
                 B["before"][0] == 0 and isinstance(B["fid"], int), (B["before"], B["fid"]))
    checks.check("after the guest ran: status -EOPNOTSUPP naming what is missing",
                 B["after"][0] == -EOPNOTSUPP and WHY[opt.broken] in (B["after"][1] or ""), B["after"])
    # counted before the unload: events keeps counting until the run ends
    checks.check("the accepted filter never matched", B["pre"] == 0, B["pre"])
    checks.check("a filter added after that is refused",
                 isinstance(B["late"], str) and "not supported" in B["late"] and WHY[opt.broken] in B["late"],
                 B["late"])
    checks.check("osi_isf unloaded: status -ENODEV", B["gone"][0] == -ENODEV, B["gone"])
    checks.check("osi_isf loaded again with the kernel's ISF: pending, then 1, and the filter follows",
                 B["reload"][0] == 0 and B["back"] == (1, None) and B["back_events"] > 0,
                 (B["reload"], B["back"], B["back_events"]))
    sys.exit(checks.report())

LONG = "pflongname_abcdefghij"      # comm: pflongname_abcd
NAMES = {"pfpend": "/tmp/pfpend", "pfexact": "/tmp/pfexact", "pfpre_a": "/tmp/pfpre_a", "pfpre_b": "/tmp/pfpre_b",
         "pfother": "/tmp/pfother", LONG[:15]: "/tmp/" + LONG, "pfvictim": "/tmp/pfvictim", "pfearly": "/tmp/pfearly"}
F = {}          # filter id -> (kind, value)
ADDING = {}     # filters being added, or added but not seen by every vCPU yet: id -> (kind, value)
GRACE = {}      # id -> the vCPUs whose next switch may not see it yet
S = {"checks": {}, "prog": set(), "pending": {}, "midexec": 0, "bad": [], "events": 0, "badev": [], "last": {}, "firsts": {}, "victim": None, "reuse": 0, "victim_runs": set(), "matchbad": 0}


def name_is(name, w):
    return name == w or (len(w) > 15 and len(name) == 15 and w[:15] == name)


def expected(pid, start, name, filters=None):
    mask = 0
    for fid, (kind, v) in dict(F if filters is None else filters).items():   # F changes on other threads
        ok = {"name": lambda: any(name_is(name, w) for w in v),
              "prefix": lambda: any(name.startswith(w) if len(w) <= 15 else (len(name) == 15 and w[:15] == name)
                                    for w in v),
              "pid": lambda: pid == v, "proc": lambda: (pid, start) == v}[kind]()
        mask |= ok << fid
    return mask


def add(kind, v, **kw):
    # The engine evaluates a new filter at the next switch it notes, and every vCPU's mask again
    # before its next block, but a switch it noted just before the add can reach the checks here
    # after the add (its callbacks wait for the GIL): until a vCPU's first switch after the add
    # returns, its mask may lack the filter. Its id is the lowest free one (none are removed).
    fid = min(set(range(64)) - set(F) - set(ADDING))
    ADDING[fid] = (kind, v)
    got = panda.proc_filter_add(**kw)
    assert got == fid, (got, fid)
    F[fid] = (kind, v)
    GRACE[fid] = set(range(opt.smp))
    return fid


def exact(i, key, mask):
    """mask is the filters process key satisfies, but for filters vCPU i may not see yet."""
    f = {**F, **ADDING}
    late = [k for k in f if k in ADDING and (k not in GRACE or i in GRACE.get(k, ()))]
    for n in range(len(late) + 1):
        for drop in itertools.combinations(late, n):
            if mask == expected(*key, filters={k: v for k, v in f.items() if k not in drop}):
                return True
    return False


def seen(i):
    """vCPU i's switch has been checked: from here its masks have every added filter."""
    for k, g in list(GRACE.items()):
        g.discard(i)
        if not g:
            GRACE.pop(k, None)
            ADDING.pop(k, None)


# A filter added before the machine exists (before panda.run(), so before panda_init: no main loop
# yet). It registers, and matches its program once the guest runs.
if not opt.broken:
    F[P["id"]] = ("name", ["pfpend"])
E = {"before_init": not getattr(panda, "_initialized_panda", False)}
try:
    E["id"] = panda.proc_filter_add(name="pfearly")
    F[E["id"]] = ("name", ["pfearly"])
except RuntimeError as e:
    E["id"] = str(e)


def truth(cpu):
    p = osi.get_current_process(cpu)
    if p == ffi.NULL:
        return None
    return (p.pid, p.create_time, ffi.string(p.name).decode(errors="replace") if p.name != ffi.NULL else "")


U = {}


@panda.cb_proc_filter_changed
def changed(cpu, old, new):
    # on the vCPU's thread, at the provider's switch or program start or a filter's refresh: the
    # new mask is the current process's
    i = cpu.cpu_index
    S["events"] += 1
    key = truth(cpu)
    if old == new or old != S["last"].get(i, 0) or panda.proc_filter_mask(cpu) != new or \
            (key is not None and "gone" not in U and not exact(i, key, new)):
        S["badev"].append((i, key, hex(old), hex(new), hex(S["last"].get(i, 0))))
    S["last"][i] = new
    if "back" in U and new:
        U["back"] += 1
    if "back" in U and "pend" in U and new >> U["pend"] & 1:
        U["pend_hit"] = U.get("pend_hit", 0) + 1


def check(cpu, where):
    if "gone" in U:     # the provider unloaded: the masks are 0 (checked at the end)
        return
    key = truth(cpu)
    if key is None:
        return
    i = cpu.cpu_index
    if key[2] == "pfvictim":
        if S["victim"] is None:
            # the first victim: a pid filter and an exact-process filter for it, from here; every
            # vCPU's mask is evaluated again before its next block
            S["victim"] = key[:2]
            add("pid", key[0], pid=key[0])
            add("proc", key[:2], pid=key[0], start=key[1])
            return
        S["victim_runs"].add(key[:2])
    mask, want = panda.proc_filter_mask(cpu), expected(*key)
    if mask != want and exact(i, key, mask):
        want = mask
    seen(i)
    S["checks"][where] = S["checks"].get(where, 0) + 1
    if where == "exec" and key[2] == "pfearly" and isinstance(E["id"], int):
        E.setdefault("hit", []).append(bool(mask >> E["id"] & 1))
    if where == "exec" and key[2] == "pfpend":
        P.setdefault("hit", []).append(bool(mask >> P["id"] & 1))
    if where == "exec" and key[2] in NAMES and key not in S["firsts"]:
        S["firsts"][key] = mask == want     # the program's start (its exec), before its first instruction
    pend = S["pending"].pop(key, None)
    if pend and where == "exec" and mask == want:
        S["midexec"] += 1
    elif pend and where != "switch":
        S["bad"].append(pend)               # user code ran with it: not a switch in an exec
    if mask != want and where == "switch" and key[2] in NAMES:
        # A switch into a process in the middle of its exec (the kernel has set the new name, the
        # program start is not reported yet; it may sleep and switch more than once there) still
        # has the old program's mask; fine if its program start makes it exact, before any user
        # instruction.
        S["pending"][key] = pend or (where, i, key, hex(mask), hex(want))
    elif mask != want and len(S["bad"]) < 20:
        S["bad"].append((where, i, key, hex(mask), hex(want)))
    if any(panda.proc_filter_match(cpu, f) != bool(mask >> f & 1) for f in list(F)):
        S["matchbad"] += 1


@panda.ppp("osi_isf", "on_osi_isf_program")
def program(cpu, prog):
    S["prog"].add(cpu.cpu_index)    # osi_isf: this, the engine's program start, then on_task_change


@panda.ppp("osi", "on_task_change")
def task_change(cpu):
    # osi_isf reports a switch or a program start to the engine first, then here: a vCPU's
    # process changes only at these points, so the mask now holds until the process's first user
    # instruction and on
    i = cpu.cpu_index
    check(cpu, "exec" if i in S["prog"] else "switch")
    S["prog"].discard(i)


@panda.hypercall(testlib.MAGIC)
def hypercall(cpu):     # fastcov's own hypercalls (x86_64, aarch64, riscv32, riscv64): user mode, in the program
    check(cpu, "user")


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    elf = base64.b64decode(fastcov_programs.PROGRAMS[prog])
    for path in set(NAMES.values()):
        agent.put(path, elf)
    rc, out = agent.run("echo $PPID")
    agent_pid = int(out.split()[-1])
    add("name", ["pfexact", LONG], name=["pfexact", LONG])
    add("prefix", ["pfpre_"], prefix="pfpre_")
    add("pid", agent_pid, pid=agent_pid)
    loop = "(while :; do /bin/true; done) & "
    for _ in range(opt.runs):
        agent.run(loop + "/tmp/pfpend; /tmp/pfexact; /tmp/pfpre_a; /tmp/pfpre_b; /tmp/pfother; /tmp/" + LONG +
                  "; /tmp/pfearly; sh -c 'exec /tmp/pfexact'; sh -c 'exec /tmp/pfpre_b'; sh -c 'exec /tmp/pfother'; kill $!")
    # pids recycle at 300 once pid_max is low (RESERVED_PIDS + 4): the 320 forks wrap the counter
    # into the four pids 300-303, then pids go round them, so the first victim's pid comes back
    # within the eight victims. One recyclable pid alone is too few: a kernel worker created at
    # the wrong moment can hold it and every fork fails. pid_max goes back afterwards.
    rc, out = agent.run("echo 304 > /proc/sys/kernel/pid_max; i=0; while [ $i -lt 320 ]; do (:); i=$((i+1)); done; "
                        "i=0; while [ $i -lt 8 ]; do /tmp/pfvictim; i=$((i+1)); done; "
                        "echo 32768 > /proc/sys/kernel/pid_max")
    if rc != 0:
        print("PROCFILTER-VICTIM", rc, repr(out[-400:]), flush=True)
    S["status"] = panda.proc_filter_status()
    # the provider unloads with filters registered: a busy loop with a pid filter keeps a vCPU's
    # mask non-zero there, so every mask becomes 0, with a proc_filter_changed where it was not;
    # new filters are refused
    rc, out = agent.run("(while :; do :; done) >/dev/null 2>&1 & echo $!")
    spin = int(out.split()[-1])
    add("pid", spin, pid=spin)
    agent.run("i=0; while [ $i -lt 2000 ]; do i=$((i+1)); done")     # the loop runs on a vCPU
    n = S["events"]
    U["before"] = dict(S["last"])
    U["gone"] = True
    panda.unload_plugin("osi_isf")
    agent.run(f"kill {spin}")
    agent.run("true")
    agent.run("/tmp/pfexact")
    U["events"] = S["events"] - n
    U["last"] = dict(S["last"])
    U.pop("gone")
    U["status"] = panda.proc_filter_status()
    U["pend"] = add("name", ["pfexact"], name="pfexact")   # kept, pending
    U["missing"] = panda._pf_missing
    # loaded again: the filters follow once it has paired
    U["gone"] = True
    panda.load_plugin("osi_isf", {"isf": isf})
    U["back"] = 0
    agent.run("/tmp/pfexact")
    U["back_status"] = panda.proc_filter_status()
    U.pop("gone")
    panda.end_analysis()


panda.run()
checks.check("proc_filter_status: the provider follows tasks", S["status"] == (1, None), S["status"])
firsts = [v for k, v in S["firsts"].items()]
by = {}
for (pid, start, name), ok in S["firsts"].items():
    by.setdefault(name, [0, 0])
    by[name][0] += bool(ok)
    by[name][1] += 1
v = S["victim"]
reused = [r for r in S["victim_runs"] if v and r[0] == v[0] and r[1] != v[1]]
print("PROCFILTER", prog, f"smp={opt.smp} filters={len(F)} checks={dict(S['checks'])} bad={len(S['bad']) + len(S['pending'])} midexec={S['midexec']} "
      f"events={S['events']} badev={len(S['badev'])} victim={v} reused={len(reused)} "
      "firsts=" + ",".join(f"{n}:{a}/{b}" for n, (a, b) in sorted(by.items())), flush=True)
checks.check("every switch and program start (and fastcov's user-mode hypercalls): mask exact",
             not S["bad"] and not S["pending"], (S["bad"] + list(S["pending"].values()))[:5])
checks.check("proc_filter_match agrees with the mask", S["matchbad"] == 0, S["matchbad"])
checks.check("proc_filter_changed: only changes, chained per vCPU", S["events"] > 0 and not S["badev"],
             (S["events"], S["badev"][:5]))
want = {"pfexact", "pfpre_a", "pfpre_b", "pfother", LONG[:15], "pfvictim", "pfearly", "pfpend"}
checks.check("every program ran and was checked", want <= set(by), sorted(by))
checks.check("every program start (incl. exec from a shell): mask exact before its first instruction",
             all(firsts) and len(firsts) >= 6, by)
checks.check("pid reused by a later victim: pid filter on, exact-process filter off there", len(reused) >= 1,
             (v, sorted(S["victim_runs"])))
print("PROCFILTER-UNLOAD", U, flush=True)
checks.check("provider unloaded: every vCPU's last proc_filter_changed is to 0",
             (U.get("events", 0) > 0 or not any(U["before"].values())) and not any(U["last"].values()), U)
checks.check("provider unloaded: a filter added is kept, pending, and pandare2 says osi_isf was unloaded",
             isinstance(U.get("pend"), int) and "osi_isf was unloaded" in (U.get("missing") or ""), U)
checks.check("provider unloaded: proc_filter_status -ENODEV", U["status"][0] == -19, U["status"])
checks.check("osi_isf loaded again: status 1 and the filters match again",
             U["back_status"] == (1, None) and U["back"] > 0, (U["back_status"], U["back"]))
checks.check("osi_isf loaded again: the filter added while it was unloaded matches",
             U.get("pend_hit", 0) > 0, U.get("pend_hit"))
checks.check("a filter added before any provider: pending, then matched its program once osi_isf loaded",
             P.get("hit") and all(P["hit"]), P)
checks.check("a filter added before the machine exists: registered, matched its program",
             E["before_init"] and isinstance(E["id"], int) and E.get("hit") and all(E["hit"]), E)
sys.exit(checks.report())
