"""The x86 TSC rate under x-tsc-vclock (rr-ready): which rate a snapshot load picks, and a replay
that cannot run at its recording's rate is refused.

Run: panda-python tests/rr_tsc.py <dir>/debian-13-x86_64.json [workdir]

Under x-tsc-vclock the TSC follows the virtual clock at a rate in kHz (engine 0120): the host
counter's, measured at startup, or the one a loaded snapshot ran at. The snapshot names it in the
timer/vclock-tsc subsection; without it, a snapshot with icount state ran at 1 tick/ns (saved
without x-tsc-vclock, or a recording made before 0120) and one without icount state at about the
host's rate. Each process here runs in its own child:

- save: a process with -icount and without x-tsc-vclock boots from the image's root snapshot and
  saves tsc-icount (icount state, no subsection: the shape of a pre-0120 recording's start
  snapshot).
- record (capabilities=["record"]): the rate before any load is the measured one; loading root
  keeps it (no subsection, no icount state); loading tsc-icount gives 1000000 kHz. It then loads
  root and records `cat /proc/uptime`, whose start snapshot carries the measured rate.
- replay (Panda.run_replay, rr-ready): the rate after the load is the recorder's, not this
  process's own measurement, and the guest prints the recorded output again.
- live, live-record: go_live() from a point that the record process saved at 1000000 kHz, as if it
  came from another host: refused, or with capabilities=["record"] run at that rate.
- replay without x-tsc-vclock (-accel tcg,thread=single, no rr-ready): x-rr-begin-replay must
  refuse the recording, naming rr-ready, instead of replaying its rdtsc at 1 tick/ns.

x86 only (the TSC); on other images it prints SKIP and passes.
"""
import ctypes
import json
import os
import subprocess
import sys
import tempfile

from pandare2 import Panda

PANDA_TEST = dict(area="rr", tier="guest", fixture="cloud-debian-13", arches=["x86_64"],
                  args=["{fixture}", "{work}"])

REFUSED = "replay it with -accel tcg,rr-ready=on"
CMD = "cat /proc/uptime; echo rrtsc-$((6*7))"


def khz(panda):
    """cpu_timers_vclock_tsc_khz() of this process's engine (0: no x-tsc-vclock)"""
    if not hasattr(khz, "fn"):
        # the engine is already loaded: this dlopen returns the same handle
        khz.fn = ctypes.CDLL(panda.libpanda_path).cpu_timers_vclock_tsc_khz
        khz.fn.restype = ctypes.c_int64
        khz.fn.argtypes = []
    return int(khz.fn())


def child(mode, image, name, out):
    base = os.path.basename(name)
    seen = {}
    if mode == "save":
        panda = Panda(generic=image, extra_args=["-icount", "shift=auto"])

        @panda.queue_blocking
        def drive():
            seen["revert"] = panda.revert_sync("root")
            seen["cmd"] = panda.run_serial_cmd("echo save-$((6*7))", timeout=120)
            seen["savevm"] = panda.run_monitor_cmd("savevm tsc-icount")
            seen["khz"] = khz(panda)
            panda.end_analysis()
        panda.run()
    elif mode == "record":
        panda = Panda(generic=image, capabilities=["record"])

        @panda.queue_blocking
        def drive():
            seen["measured"] = khz(panda)
            seen["revert_root"] = panda.revert_sync("root")
            seen["root"] = khz(panda)
            seen["revert_icount"] = panda.revert_sync("tsc-icount")
            seen["icount"] = khz(panda)
            panda.save_point("tsc-rate")        # a recordable machine's snapshot at 1000000 kHz
            seen["revert_root2"] = panda.revert_sync("root")
            seen["root2"] = khz(panda)
            panda.record(name)
            panda.wait_rr("record")
            seen["serial"] = panda.run_serial_cmd(CMD, timeout=120)
            panda.end_record()
            panda.wait_rr("off")
            panda.end_analysis()
        panda.run()
    elif mode in ("live", "live-record"):       # from that snapshot, as if it came from another host
        panda = Panda(generic=image, capabilities=["record"] if mode == "live-record" else None)

        @panda.queue_blocking
        def drive():
            try:
                panda.go_live("tsc-rate")
                seen["khz"] = khz(panda)
            except RuntimeError as e:
                seen["exc"] = str(e)
            panda.end_analysis()
        panda.run()
    elif mode == "replay":
        panda = Panda(generic=image)
        panda.run_replay(name)
        seen["loaded"] = khz(panda)
        seen["serial"] = panda.replay_serial.decode(errors="replace")
    else:
        # The machine run_replay builds, but -accel tcg,thread=single without rr-ready (so without
        # x-tsc-vclock); ioeventfd off as rr-ready would set it.
        panda = Panda(generic=image)
        args = []
        for a in panda._replay_machine_args:
            if a.startswith("tcg,") and "rr-ready=on" in a:
                a = ",".join(p for p in a.split(",") if p != "rr-ready=on")
                args += [a, "-global", "virtio-pci.ioeventfd=off"]
            else:
                args.append(a)
        start, end = panda._machine_span
        panda.panda_args[start:end] = args
        panda._replay_machine_args = None
        seen["args"] = " ".join(panda.panda_args)
        try:
            panda.run_replay(name)
            seen["ran"] = True
        except Exception as e:
            seen["exc"] = str(e)
        seen["serial"] = (panda.replay_serial or b"").decode(errors="replace") \
            if hasattr(panda, "replay_serial") else ""
    with open(out, "w") as f:
        json.dump(seen, f)


def run_child(mode, image, name, work):
    out, log = os.path.join(work, f"{mode}.json"), os.path.join(work, f"{mode}.log")
    with open(log, "w") as f:
        try:
            rc = subprocess.run([sys.executable, "-u", __file__, "--child", mode, image, name, out],
                                stdout=f, stderr=subprocess.STDOUT, timeout=900).returncode
        except subprocess.TimeoutExpired:
            rc = "timeout"
    res = json.load(open(out)) if rc == 0 and os.path.exists(out) else {}
    print(f"{mode}: rc={rc} {json.dumps({k: v for k, v in res.items() if k != 'args'})[:400]} (log {log})")
    return res, open(log, errors="replace").read()


def main():
    image = sys.argv[1]
    work = sys.argv[2] if len(sys.argv) > 2 else tempfile.mkdtemp(prefix="rr_tsc-")
    arch = json.load(open(image)).get("arch", os.path.basename(image))
    if "x86_64" not in arch:
        print(f"SKIP: the TSC rate is x86's ({arch})")
        return
    name = os.path.join(work, "r")
    sv, _ = run_child("save", image, name, work)
    rec, _ = run_child("record", image, name, work)
    rep, _ = run_child("replay", image, name, work)
    lv, _ = run_child("live", image, name, work)
    lvr, _ = run_child("live-record", image, name, work)
    bad, badlog = run_child("novclock", image, name, work)
    for ln in badlog.splitlines():
        if "PANDA record/replay" in ln:
            print(f"  novclock: {ln.strip()}")
    m = rec.get("measured") or 0
    # the guest's uptime, from its TSC clocksource, and the marker
    lines = [ln.strip() for ln in rec.get("serial", "").splitlines() if ln.strip()]
    uptime = lines[0] if len(lines) == 2 and lines[1] == "rrtsc-42" else "none"
    checks = {
        "a process without x-tsc-vclock saves a snapshot with icount state":
            sv.get("savevm", "Error").strip() == "" and sv.get("khz") == 0,
        "x-tsc-vclock: the measured rate is plausible (1 MHz..10 GHz)": 1000 <= m <= 10000000,
        "a snapshot without the subsection or icount state runs at the host rate":
            rec.get("root") == m and rec.get("root2") == m,
        "a snapshot with icount state and no subsection (pre-0120 recording) runs at 1 tick/ns":
            rec.get("revert_icount", "x").strip() == "" and rec.get("icount") == 1000000,
        "the replay runs at the recorder's rate": rep.get("loaded") == m,
        "the replay prints the recorded output (the guest's uptime) again":
            uptime != "none" and uptime in rep.get("serial", "") and "rrtsc-42" in rep.get("serial", ""),
        "go_live of a point with another host's rate is refused, with both rates and the way out":
            "ran at 1000000 kHz" in lv.get("exc", "") and 'capabilities=["record"]' in lv["exc"],
        "go_live with the record capability keeps the point's rate": lvr.get("khz") == 1000000,
        "a replay without x-tsc-vclock is refused, naming rr-ready":
            REFUSED in badlog and "rrtsc-42" not in bad.get("serial", ""),
    }
    for k, ok in checks.items():
        print(f"  {'PASS' if ok else 'FAIL'} {k}")
    sys.exit(0 if all(checks.values()) else 1)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        child(*sys.argv[2:6])
    else:
        main()
