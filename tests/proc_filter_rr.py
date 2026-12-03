"""Process filters in record/replay: a filtered callback, filtered hooks and proc_filter_changed see
the same calls in a replay as in the recording, and filters registered only in a replay work.

Run: panda-python tests/proc_filter_rr.py <dir>/busybox-<arch>.json [workdir] [--runs R]

On a busybox test machine with osi_isf (the kernel's ISF next to it). The workload runs one static
program (tests/programs/fastcov_<arch>.S) R times through each of two copies, /tmp/pfa and
/tmp/pfb. Each run below is a child process (one Panda per process); the machine's snapshot is
copied into the work directory, which holds the recordings' snapshots.
- record A, with osi_isf and the analysis: process filters by name (pfa, pfb); a Python
  before_block_exec callback filtered on pfa; at the program's entry point a hook filtered on both
  filter ids (either matches), a hook with procname="pfb" (a filter it owns) and an unfiltered hook;
  proc_filter_changed. Each call is noted, in order, with its vCPU and pc (and process), while recording.
- replay A, with the same analysis: exactly the same calls, in the same order, at the same pcs.
- record B, without osi_isf or any filter.
- replay B, twice, with the analysis registered only in the replay (and a pid filter added at the
  first pfb's program start): the two replays agree, each filtered hook hits in exactly the processes
  (and as often) as the unfiltered hook in its filters' programs, the callback runs only in pfa
  and only on a vCPU whose mask has its filter.
"""
import argparse
import base64
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from collections import Counter

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "programs"))
import testlib  # noqa: E402
import fastcov_programs  # noqa: E402
from testmachine import Agent, Machine, agent_key  # noqa: E402

NAMES = ("pfa", "pfb")


def isf_of(m):
    args = m.image["extra_args"]
    kernel = args[args.index("-kernel") + 1]
    return os.path.join(os.path.dirname(kernel),
                        f"cosi.{os.path.basename(kernel).rsplit('.', 1)[1]}.json.xz")


def program(m):
    elf = base64.b64decode(fastcov_programs.PROGRAMS[agent_key(m.image)])
    end = "<" if elf[5] == 1 else ">"
    return elf, struct.unpack_from(end + ("Q" if elf[4] == 2 else "I"), elf, 24)[0]


def child(mode, image, work, runs, smp):
    from pandare2 import Panda
    m = Machine(image, smp=smp)
    elf, entry = program(m)
    qcow = os.path.join(work, "snapshot.qcow2")
    rec = os.path.join(work, "A" if mode.endswith("A") else "B")
    record = mode.startswith("record")
    analysis = mode != "recordB"
    panda = Panda(generic=m.generic(qcow, os.path.join(work, mode + ".console")),
                  capabilities=["record"] if record else None)
    ffi = panda.ffi
    st = {"seq": [], "bl": [], "blocks": 0, "bh": hashlib.sha256(), "bad": 0, "hits": {}, "pidf": None}

    def on():
        return bool(panda.libpanda.rr_on())

    def ic(cpu):
        # where: the guest pc (the instruction count can't be read inside a block)
        return int(panda.arch.get_pc(cpu))

    if analysis:
        panda.load_plugin("hooks")
        panda.load_plugin("osi", {"disable-autoload": "true"})
        panda.load_plugin("osi_isf", {"isf": isf_of(m)})
        osi = panda.plugins["osi"]
        fid = {n: panda.proc_filter_add(name=n) for n in NAMES}

        def proc(cpu):
            p = osi.get_current_process(cpu)
            if p == ffi.NULL:
                return [-1, "?"]
            return [int(p.pid), ffi.string(p.name).decode(errors="replace") if p.name != ffi.NULL else ""]

        @panda.cb_before_block_exec(observe_only=True)
        def blocks(cpu, tb):
            if not on():
                return
            st["blocks"] += 1
            pc = ic(cpu)      # tb.pc is not the pc for position-independent blocks
            # (a block's length may differ: the hypercall's block is translated again in a replay)
            st["bh"].update(b"%d %x;" % (cpu.cpu_index, pc))
            st["bl"].append((cpu.cpu_index, pc))
            if not panda.proc_filter_mask(cpu) >> fid["pfa"] & 1:
                st["bad"] += 1
        panda.set_callback_proc_filter("blocks", fid["pfa"])

        @panda.cb_proc_filter_changed(observe_only=True)
        def changed(cpu, old, new):
            if on():
                st["seq"].append(["chg", cpu.cpu_index, int(old), int(new), ic(cpu)])

        def hook(key, **kw):
            st["hits"][key] = []

            def fn(cpu, tb, h):
                if on():
                    p = proc(cpu)
                    st["hits"][key].append(p)
                    st["seq"].append([key, cpu.cpu_index, p, ic(cpu)])
            panda.hook(entry, kernel=False, observe_only=True, **kw)(fn)

        hook("both", proc_filter=[fid["pfa"], fid["pfb"]])
        hook("owned", procname="pfb")
        hook("all")
        if mode.startswith("replayB"):
            st["hits"]["pid"] = []

            @panda.ppp("osi_isf", "on_osi_isf_program", observe_only=True)
            def started(cpu, p):
                # a filter added in the replay, at a program start
                if st["pidf"] is None and on() and p.name != ffi.NULL and ffi.string(p.name) == b"pfb":
                    st["pidf"] = [int(p.pid), panda.proc_filter_add(pid=p.pid)]

                    def fn(cpu, tb, h):
                        if on():
                            st["hits"]["pid"].append(proc(cpu))
                    panda.hook(entry, kernel=False, observe_only=True, proc_filter=st["pidf"][1])(fn)

    if record:
        agent = Agent(panda)

        @panda.hypercall(testlib.MAGIC, observe_only=True)
        def hc(cpu):        # fastcov's own hypercalls
            pass

        @panda.queue_blocking
        def drive():
            m.revert(panda, agent)
            for n in NAMES:
                agent.put("/tmp/" + n, elf)
            panda.record(rec)
            panda.wait_rr("record")
            st["out"] = agent.run(f"i=0; while [ $i -lt {runs} ]; do /tmp/pfa; /tmp/pfb; i=$((i+1)); done; "
                                  "echo done")[1].decode(errors="replace")
            panda.end_record()
            panda.wait_rr("off")
            panda.end_analysis()
        panda.run()
    else:
        panda.run_replay(rec)
        st["out"] = "done"
    st["bh"] = st["bh"].hexdigest()
    with open(os.path.join(work, mode + ".json"), "w") as f:
        json.dump(st, f)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("work", nargs="?")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--smp", type=int, default=1)
    o = ap.parse_args()
    m = Machine(o.image, smp=o.smp)
    work = o.work or tempfile.mkdtemp(prefix="proc-filter-rr-")
    os.makedirs(work, exist_ok=True)
    # a private copy: the recordings' snapshots go into it
    shutil.copy(m.snapshot, os.path.join(work, "snapshot.qcow2"))
    checks = testlib.Checks(m.arch)
    R = {}
    for mode in ("recordA", "replayA", "recordB", "replayB", "replayB2"):
        testlib.progress(mode)
        p = subprocess.run([sys.executable, "-u", __file__, "--child", mode, o.image, work,
                            str(o.runs), str(o.smp)], timeout=1800)
        out = os.path.join(work, mode + ".json")
        R[mode] = json.load(open(out)) if p.returncode == 0 and os.path.exists(out) else None
        checks.check(mode + ": completes", R[mode] is not None and "done" in R[mode]["out"], p.returncode)
        if R[mode] is None:
            sys.exit(checks.report("PROCFILTER_RR"))

    def summary(r):
        return {"blocks": r["blocks"], "bad": r["bad"], "chg": sum(1 for x in r["seq"] if x[0] == "chg"),
                **{k: dict(Counter(n for _, n in v)) for k, v in r["hits"].items()}}
    for k in ("recordA", "replayA", "replayB", "replayB2"):
        print("PFRR", k, json.dumps(summary(R[k])), "pidf=%s" % R[k]["pidf"], flush=True)

    a, ra = R["recordA"], R["replayA"]
    checks.check("record: the filtered callback runs, only in its filter", a["blocks"] > 0 and a["bad"] == 0,
                 (a["blocks"], a["bad"]))
    checks.check("record: proc_filter_changed runs", any(x[0] == "chg" for x in a["seq"]))
    diff = next(((i, x, y) for i, (x, y) in enumerate(zip(ra["seq"], a["seq"])) if x != y), None)
    checks.check("replay A: the same hook hits and proc_filter_changed calls, in order, at the same pcs",
                 ra["seq"] == a["seq"], (len(ra["seq"]), len(a["seq"]), diff))
    checks.check("replay A: the same filtered callback calls (blocks, vCPU, pc)",
                 (ra["blocks"], ra["bh"]) == (a["blocks"], a["bh"]),
                 (ra["blocks"], a["blocks"], next(((i, x, y) for i, (x, y) in enumerate(zip(ra["bl"], a["bl"])) if x != y), None)))
    for k in ("recordA", "replayA", "replayB"):
        r = R[k]
        per = {h: Counter(p for p, n in v if n in NAMES) for h, v in r["hits"].items()}
        names = {p: n for v in r["hits"].values() for p, n in v}
        want = {"both": per["all"], "owned": Counter({p: c for p, c in per["all"].items() if names[p] == "pfb"})}
        if r["pidf"]:
            want["pid"] = Counter({p: c for p, c in per["all"].items() if p == r["pidf"][0]})
        checks.check(f"{k}: the unfiltered hook hits in {o.runs} pfa and {o.runs} pfb processes",
                     Counter(names[p] for p in per["all"]) == Counter({n: o.runs for n in NAMES}), dict(per["all"]))
        for h, w in want.items():
            got = Counter(p for p, n in r["hits"][h])
            checks.check(f"{k}: hook {h}: the processes and hits of its filters", got == w and sum(w.values()) > 0,
                         (dict(got), dict(w)))
    rb, rb2 = R["replayB"], R["replayB2"]
    checks.check("replay B (filters only in the replay): the filtered callback runs, only in its filter",
                 rb["blocks"] > 0 and rb["bad"] == 0, (rb["blocks"], rb["bad"]))
    checks.check("replay B: a pid filter added at a program start in the replay", rb["pidf"] is not None)
    checks.check("replay B twice: the same calls",
                 (rb["seq"], rb["blocks"], rb["bh"], rb["hits"]) == (rb2["seq"], rb2["blocks"], rb2["bh"], rb2["hits"]),
                 (len(rb["seq"]), len(rb2["seq"]), rb["blocks"], rb2["blocks"]))
    sys.exit(checks.report(f"PROCFILTER_RR work={work}"))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        child(sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5]), int(sys.argv[6]))
    else:
        main()
