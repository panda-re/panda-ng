"""syscalls2's calls under record/replay: a replay reports the recording's calls, and a raw
register write from a syscalls2 callback while recording does not reach the guest.

Run: panda-python tests/syscall_rr.py <images>/busybox-<arch>.json [workdir]
(a tests/testmachine.py machine: x86_64, aarch64, riscv64)

Each run is its own process (one Panda per process), on one copy of the machine's snapshot:
1. record: syscalls2 with on_all_sys_enter2 and on_all_sys_return2 (every number's entry and
   return, paired by the engine), observers only; the agent runs tests/programs/scwork.c's
   signals and threads workloads and a pipeline inside the recording. Each call reported while
   recording is kept as (vCPU, the engine's call id, flags, number, arguments, return value).
2. and 3. two replays of it, in fresh processes with the same subscribers.
   Check: each replay's stream is the recording's, call for call (call ids relative to each
   vCPU's first one: the engine numbers calls from syscalls2's load, before recording began).
4. a second recording, in which an observer of getppid's return writes the guest's return
   register directly in the CPU state (not through the guest-write API) while the shell runs
   `echo $PPID`. The API's own write (arch.set_retval) is refused there (PermissionError). Check:
   the raw write is refused too, i.e. the shell prints its real parent's pid, so that the
   recording stays what a replay reproduces. A replay of that recording is run as well (180 s);
   its outcome is printed (today it does not reach the recording's end).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

import sclib
from testlib import Checks, progress

PANDA_TEST = dict(area="syscalls", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "riscv64"], plugins=["syscalls2"],
                  args=["{fixture}", "{work}"], timeout=1800)

# Known bugs: GAP while they fail, XPASS (a failure of the run) once fixed.
GAPS = {"a raw register write from a syscalls2 callback while recording is refused":
        "the engine's pairing has no record/replay admission: a raw CPU-state write from a "
        "syscalls2 callback is neither refused nor logged"}
POISON = 4242


def child(mode, image, work, name, qcow):
    from testmachine import Agent, Machine, agent_key
    machine = Machine(image)
    arch = machine.arch
    out = os.path.join(work, f"{mode}.json")
    console = os.path.join(work, f"{mode}.console.log")
    rec = mode.startswith("record")
    if rec:
        from pandare2 import Panda
        panda = Panda(generic=machine.generic(qcow, console), capabilities=["record"])
    else:
        from pandare2 import Panda
        panda = Panda(generic=machine.generic(qcow, console))
    panda.load_plugin("syscalls2")
    ffi, lib = sclib.engine(panda)
    seen = dict(api_refused=None, raw=0)
    trace = sclib.Sc2Calls(panda, arch, ffi, lib, when=lambda: panda.libpanda.rr_on())
    trace.on = True
    if mode in ("record_raw", "replay_raw"):
        nr = sclib.NR[arch]["getppid"]

        @panda.ppp("syscalls2", "on_all_sys_return2", name="poison", observe_only=True)
        def poison(cpu, pc, call, ctx):
            if ctx.no != nr or not panda.libpanda.rr_in_record():
                return
            try:
                panda.arch.set_retval(cpu, POISON)
                seen["api_refused"] = False
            except PermissionError:
                seen["api_refused"] = True
            env = panda.cpu_env(cpu)
            if arch == "x86_64":
                env.regs[0] = POISON
            elif arch == "aarch64":
                env.xregs[0] = POISON
            else:
                env.gpr[10] = POISON
            seen["raw"] += 1
    if rec:
        agent = Agent(panda)

        @panda.queue_blocking
        def drive():
            machine.revert(panda, agent)
            agent.put("/tmp/scwork", sclib.program("scwork", agent_key(machine.image)))
            panda.record(os.path.join(work, name))
            panda.wait_rr("record")
            if mode == "record":
                cmd = "/tmp/scwork signals; /tmp/scwork threads; ls -la /bin | sort | md5sum"
            else:
                cmd = "sh -c 'echo PPID=$PPID'; echo SELF=$$"
            _, o = agent.run(cmd)
            seen["out"] = o.decode(errors="replace")
            panda.end_record()
            panda.wait_rr("off")
            panda.end_analysis()
        panda.run()
    else:
        panda.run_replay(os.path.join(work, name))
    calls = [list(c[:4]) + [c.nr, list(c.args) if c.args else None, c.ret] for c in trace.calls]
    with open(out, "w") as f:
        json.dump(dict(calls=calls, **seen), f)


def rebase(calls):
    """The engine's call ids count every call since syscalls2 was loaded (before the recording
    began, in a recording process): make them relative to each vCPU's first id in the stream"""
    first = {}
    for c in calls:
        if c[2] is not None:
            first.setdefault(c[2] & 0xff, c[2] >> 8)
    return [c[:2] + [None if c[2] is None else ((c[2] >> 8) - first[c[2] & 0xff], c[2] & 0xff)] + c[3:]
            for c in calls]


def run(mode, image, work, name, qcow, timeout=900):
    log = os.path.join(work, f"{mode}.log")
    progress(f"{mode} (log {log})")
    with open(log, "w") as f:
        try:
            rc = subprocess.run([sys.executable, os.path.abspath(__file__), "--child", mode, image,
                                 work, name, qcow], stdout=f, stderr=subprocess.STDOUT,
                                timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            return "timeout", None
    try:
        with open(os.path.join(work, f"{mode}.json")) as f:
            return rc, json.load(f)
    except (OSError, ValueError):
        return rc, None


def main():
    image = sys.argv[1]
    work = sys.argv[2] if len(sys.argv) > 2 else tempfile.mkdtemp(prefix="syscall_rr-")
    os.makedirs(work, exist_ok=True)
    from testmachine import Machine
    machine = Machine(image)
    C = Checks(machine.arch, GAPS)
    qcow = os.path.join(work, "machine.qcow2")
    shutil.copy(machine.snapshot, qcow)

    rc, rec = run("record", image, work, "calls", qcow)
    C.check("the recording ran", rc == 0 and rec and rec["calls"], rc)
    if rc == 0 and rec:
        n = len(rec["calls"])
        rets = sum(1 for c in rec["calls"] if c[0] == sclib.RETURN)
        print(f"recorded {n} calls/returns ({rets} returns)")
        C.check("the recording has entries and returns", n > 1000 and rets > 500, dict(events=n, returns=rets))
        for k in (1, 2):
            rc2, rep = run(f"replay{k}", image, work, "calls", qcow)
            same = bool(rep) and rebase(rep["calls"]) == rebase(rec["calls"])
            first = None
            if rep and not same:
                a, b = rebase(rec["calls"]), rebase(rep["calls"])
                first = next((i for i in range(min(len(a), len(b))) if a[i] != b[i]), min(len(a), len(b)))
                first = dict(index=first, record=a[first:first + 2], replay=b[first:first + 2],
                             lengths=(len(a), len(b)))
            C.check(f"replay {k}: syscalls2's calls are the recording's (id, flags, number, arguments, return)",
                    rc2 == 0 and same, dict(rc=rc2, first_difference=first))

    rc, raw = run("record_raw", image, work, "raw", qcow)
    ok = rc == 0 and raw and "out" in raw
    C.check("the raw-write recording ran", ok, rc)
    if ok:
        out = raw["out"]
        ppid = out.split("PPID=")[-1].split()[0] if "PPID=" in out else None
        print(f"raw write: {raw['raw']} getppid returns written; the shell printed PPID={ppid}; "
              f"API write refused: {raw['api_refused']}")
        C.check("the guest-write API is refused from a syscalls2 callback while recording",
                raw["api_refused"] is True, raw["api_refused"])
        C.check("a raw register write from a syscalls2 callback while recording is refused",
                raw["raw"] > 0 and ppid is not None and ppid != str(POISON),
                dict(writes=raw["raw"], printed_ppid=ppid))
        # a replay that diverges from its recording may never reach the recording's end
        rc3, rep = run("replay_raw", image, work, "raw", qcow, timeout=180)
        print(f"replay of the raw-write recording: rc {rc3}, "
              f"{len(rep['calls']) if rep else '?'} events (recording: {len(raw['calls'])})")
    sys.exit(C.report(f"SYSCALL_RR arch={machine.arch}"))


if __name__ == "__main__":
    if sys.argv[1] == "--child":
        child(*sys.argv[2:7])
    else:
        main()
