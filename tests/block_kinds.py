"""Block entry and block end are instrumented separately, each from its first registration on.

Run: panda-python tests/block_kinds.py <dir>/busybox-<arch>.json [--smp N] [--case NAME]
(an image from tests/mkbusybox.py; the machine is tests/testmachine.py's). It runs at smp 1: with
several vCPUs, a Python block callback on every block of the program's loop stalls the guest
program (the same on main, independent of the instrumentation shape).

Translations carry entry sites only once an entry-kind block callback (before_block_exec,
start_block_exec, before_block_exec_invalidate_opt) has been registered, and end sites only once
an end-kind one (after_block_exec, end_block_exec) has. The first registration of the other kind
flushes the translations once. Each case runs in a child process and runs the blocks program
three times through the guest agent:
- entry-end: before_block_exec registered (disabled) before the machine starts, after_block_exec
  registered at the second run's hypercall 1, when the program's code is already translated with entry
  sites only;
- end-entry: the same with the kinds swapped.
Each callback is on from a run's hypercall 1 to its hypercall 2 (a Python call for every block
of the whole guest is slow). Both callbacks see all N loop blocks of every run they are registered for, the second one also
in the run it is registered in; the translation shape (panda_bridge_wants) has only the first
kind until then and both after; no vCPU translates through QEMU's plugin path.
"""
import argparse
import base64
import os
import subprocess
import sys
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "programs"))
from blocks_programs import PROGRAMS  # noqa: E402
from testlib import MAGIC, PROGRAM_BASE, PROGRAM_END, Checks, progress  # noqa: E402

PANDA_TEST = dict(area="engine", tier="guest", fixture="testmachine", arches=["x86_64", "aarch64"],
                  timeout=900)

N = 1000
RUNS = 3
LABELS = ["setup", "loop", "odd", "even", "fault", "fault_store", "sys"]
CASES = ["entry-end", "end-entry"]
BRIDGE_BLOCK, BRIDGE_END = 2, 4

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
ap.add_argument("--case", choices=CASES)
opt = ap.parse_args()

if opt.case is None:
    failed = []
    for case in CASES:
        progress(f"case {case}")
        cmd = [sys.executable, os.path.abspath(__file__), opt.image, "--smp", str(opt.smp), "--case", case]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=600)
        print("\n".join(f"  [{case}] {line}" for line in r.stdout.splitlines()), flush=True)
        if r.returncode:
            failed.append(case)
    print(f"BLOCK_KINDS smp{opt.smp} {'FAIL ' + ' '.join(failed) if failed else 'PASS'}")
    sys.exit(1 if failed else 0)

import cffi  # noqa: E402

from testmachine import Agent, Machine  # noqa: E402

m = Machine(opt.image, smp=opt.smp)
panda = m.panda()
arch = m.arch
C = Checks(arch)
agent = Agent(panda)
probe = cffi.FFI()
probe.cdef("bool panda_bridge_tb_trans_on(int cpu_index); unsigned panda_bridge_wants(void);")
engine = probe.dlopen(panda.libpanda_path)
first, second = opt.case.split("-")
st = {"run": 0, "labels": {}, "asid": None, "hc": [], "calls": {"entry": Counter(), "end": Counter()},
      "shape": {}, "registered": set()}


def count(kind, cpu, tb):
    pc = panda.tb_pc(cpu, tb)
    if pc == st["labels"].get("loop") and PROGRAM_BASE <= pc < PROGRAM_END \
            and panda.current_asid(cpu) == st["asid"]:
        st["calls"][kind][st["run"]] += 1


def on_entry(cpu, tb):
    count("entry", cpu, tb)


def on_end(cpu, tb, exit_code):
    count("end", cpu, tb)


def register(kind, enabled=True):
    if kind == "entry":
        panda.cb_before_block_exec(name="entry", enabled=enabled)(on_entry)
    else:
        panda.cb_after_block_exec(name="end", enabled=enabled)(on_end)
    st["registered"].add(kind)


def shape():
    return engine.panda_bridge_wants() & (BRIDGE_BLOCK | BRIDGE_END)


register(first, enabled=False)    # enabled from each run's hypercall 1 to its hypercall 2


@panda.hypercall(MAGIC, observe_only=True)
def hypercall(cpu):
    op = panda.arch.get_arg(cpu, 2, convention="syscall")
    st["hc"].append((st["run"], op))
    if op == 1:
        table = panda.arch.get_arg(cpu, 3, convention="syscall")
        raw = bytes(panda.virtual_memory_read(cpu, table, 8 * len(LABELS)))
        st["labels"] = {k: int.from_bytes(raw[8 * i:8 * i + 8], "little") for i, k in enumerate(LABELS)}
        st["asid"] = panda.current_asid(cpu)
        st["shape"][st["run"]] = shape()
        if st["run"] == 2:
            register(second)
        for kind in st["registered"]:
            panda.enable_callback(kind)
    elif op == 2:
        for kind in st["registered"]:
            panda.disable_callback(kind)


out = {"bits": {}}


@panda.queue_blocking
def drive():
    try:
        m.revert(panda, agent)
        agent.put("/tmp/blocks", base64.b64decode(PROGRAMS[arch]))
        out["runs"] = {}
        for run in range(1, RUNS + 1):
            st["run"] = run
            out["runs"][run] = agent.run("/tmp/blocks; echo rc=$?", timeout=300)
            agent.run("true")
            out["bits"][run] = [bool(engine.panda_bridge_tb_trans_on(i)) for i in range(opt.smp)]
            progress(f"run {run}: {out['runs'][run][1].strip()!r}, entry {st['calls']['entry'][run]}, "
                     f"end {st['calls']['end'][run]}, shape {st['shape'].get(run)}")
        out["final_shape"] = shape()
    except Exception as e:
        out["error"] = repr(e)
    panda.end_analysis()


panda.run()

runs = out.get("runs", {})
bit = {"entry": BRIDGE_BLOCK, "end": BRIDGE_END}
C.check("no error in the driver", "error" not in out, out.get("error"))
C.check("the program ran each time, exit 0",
        len(runs) == RUNS and all(rc == 0 and b"rc=0" in o for rc, o in runs.values()),
        {r: o[-120:] for r, (rc, o) in runs.items()})
C.check("hypercalls 1 and 2 in each run",
        st["hc"] == [(r, op) for r in range(1, RUNS + 1) for op in (1, 2)], st["hc"])
C.check(f"only the {first} kind is instrumented before the {second} callback is registered",
        st["shape"].get(1) == bit[first] and st["shape"].get(2) == bit[first], st["shape"])
C.check("both kinds are instrumented after it", st["shape"].get(3) == bit["entry"] | bit["end"]
        and out.get("final_shape") == bit["entry"] | bit["end"], (st["shape"], out.get("final_shape")))
C.check(f"the {first} callback sees all {N} loop blocks of every run",
        all(st["calls"][first][r] == N for r in range(1, RUNS + 1)), dict(st["calls"][first]))
C.check(f"the {second} callback sees all {N} loop blocks from the run it is registered in",
        st["calls"][second][1] == 0 and all(st["calls"][second][r] == N for r in (2, 3)),
        dict(st["calls"][second]))
C.check("no vCPU translates through the plugin path",
        all(b == [False] * opt.smp for b in out["bits"].values()), out["bits"])
sys.exit(C.report(f"BLOCK_KINDS {opt.case} arch={arch} smp{opt.smp} entry={dict(st['calls']['entry'])} end={dict(st['calls']['end'])}"))
