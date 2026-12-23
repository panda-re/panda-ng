"""From a replay to a live guest: a snapshot saved inside a replay, and the guest that goes on from it.

Run: panda-python tests/go_live.py <dir>/debian-13-x86_64.json [workdir]

Each step is a process of its own:
  record   a command that reads and writes the disk and calls sync, then sleeps
  plain    replays it: a digest of every exception (instruction count, number, pc), which the next
           replay must repeat
  save     replays it with a savevm in the middle (Panda.save_point): first where a disk request is
           in flight, which must be refused, then at a sync; the replay must end as `plain` did.
           go_live() in a replay must be refused
  many     saves at one sync after another, then goes back to the first of these points (QEMU's
           replay_seek, which loads the snapshot) and on to the end: the same state at the point and
           the same exceptions after it as the first time
  live     loads that snapshot in an ordinary guest (Panda.go_live): the same registers and RAM as
           at the point; the interrupted command finishes with the recording's output; clocks,
           timers, disk, network, console and new processes work
  rerec    goes live on the recordable machine and records at once, in the middle of the command's
           disk I/O; saves a snapshot while recording; go_live() while recording must be refused.
           Then a second recording in the same process, begun while a loop writes to the disk
  rereplay replays the first of these past the instruction of the savevm, goes back to that
           snapshot, which the recording made, and on to the end. On the way it goes back to two
           instructions whose nearest snapshots in the image are the first recording's
  third    replays the second one
"""
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time

from pandare2 import Panda

PANDA_TEST = dict(area="rr", tier="guest", fixture="cloud-debian-13",
                  arches=["x86_64", "aarch64", "riscv64"], args=["{fixture}", "{work}"])

COMMAND = ("ls -R /usr/share/doc | wc -l; echo point > /root/f; sync; sync; sync; sync; sync; sync; "
           "sleep 1; cat /root/f; echo recorded-$((6*7))")
LOW = 60_000_000        # an instruction count early in the second recording, before the first one's point
AGAIN = "ls -R /usr/lib | wc -l; echo again > /root/g; sync; cat /root/g; echo again-$((6*7))"


def ramhash(panda):
    h = hashlib.sha256()
    base = {"x86_64": 0x100000, "aarch64": 0x40000000, "riscv64": 0x80000000}[panda.arch_name]
    for a in range(base, base + (512 << 20), 1 << 20):
        h.update(panda.physical_memory_read(a, 1 << 20))
    return h.hexdigest()


def state(panda):
    return {"regs": {k: str(v) for k, v in panda.dbg.regs().items()}, "ram": ramhash(panda)}


def refused(fn, *args):
    try:
        fn(*args)
    except (RuntimeError, ValueError) as e:
        return str(e)
    return None


def count_exceptions(panda, seen):
    digest = hashlib.sha256()
    seen["log"] = []

    @panda.cb_before_handle_exception(observe_only=True)
    def exc(cpu, index):
        if panda.libpanda.rr_on():
            seen["icount"] = panda.rr_get_guest_instr_count()
            seen["n"] = seen.get("n", 0) + 1
            seen["log"].append([seen["icount"], index, panda.arch.get_pc(cpu)])
            digest.update(repr(seen["log"][-1]).encode())
            seen["digest"] = digest.hexdigest()
        return index


def record(panda, seen, work):
    @panda.queue_blocking
    def drive():
        panda.revert_sync("root")
        syms = panda.run_serial_cmd(r"grep -E ' T (io_schedule|ksys_sync)$' /proc/kallsyms")
        seen["syms"] = {n: int(a, 16) for a, n in re.findall(r"([0-9a-f]{16}) T (\w+)", syms)}
        panda.record(f"{work}/first")
        panda.wait_rr("record")
        seen["output"] = panda.run_serial_cmd(COMMAND, timeout=600)
        panda.end_record()
        panda.wait_rr("off")
        panda.end_analysis()
    panda.run()


def save(panda, seen, work, syms):
    count_exceptions(panda, seen)

    @panda.queue_blocking
    def drive():
        dbg = panda.dbg
        seen["busy"] = []
        bp = dbg.breakpoint(syms["io_schedule"], kernel=True, observe_only=True)
        for _ in range(20):         # a task waits for its request: in flight, unless just done
            if not dbg.wait(600):
                return
            seen["busy"].append(refused(panda.save_point, "busy"))
            if seen["busy"][-1]:
                break
            dbg.cont()
        bp.delete()
        bp = dbg.breakpoint(syms["ksys_sync"], kernel=True, observe_only=True)
        dbg.cont()
        seen["save"] = "no sync"
        for _ in range(8):          # the disk may still be busy at the first
            if not dbg.wait(600):
                return
            seen["save"] = refused(panda.save_point, "point")
            if not seen["save"]:
                break
            dbg.cont()
        seen["save"] = seen["save"] or refused(panda.save_point, "point")   # replaces the first
        seen["number"] = refused(panda.save_point, "1")
        seen["reserved"] = [refused(panda.save_point, n) for n in ("root", "rr-first")]
        seen["go_live"] = refused(panda.go_live, "root")
        seen["at"] = panda.rr_get_guest_instr_count()
        seen.update(state(panda))
        bp.delete()
        dbg.cont()
    panda.run_replay(f"{work}/first")
    seen["serial"] = panda.replay_serial.decode(errors="replace")


def many(panda, seen, work, syms):
    count_exceptions(panda, seen)
    seen["points"] = []

    @panda.queue_blocking
    def drive():
        dbg = panda.dbg
        bp = dbg.breakpoint(syms["ksys_sync"], kernel=True, observe_only=True)
        while len(seen["points"]) < 3:
            if not dbg.wait(600):
                return
            if not refused(panda.save_point, f"many{len(seen['points'])}"):
                seen["points"].append({"at": panda.rr_get_guest_instr_count(), **state(panda)})
            if len(seen["points"]) == 3:
                bp.delete()
            dbg.cont()
        time.sleep(1)       # go on a little past the last one
        first = seen["points"][0]
        panda.run_monitor_cmd("stop")
        seen["before_seek"], mark = panda.rr_get_guest_instr_count(), len(seen["log"])
        seen["seek"] = panda.run_monitor_cmd(f"replay_seek {first['at']}", timeout=120)
        for _ in range(600):
            if "paused" in panda.run_monitor_cmd("info status"):
                break
            time.sleep(0.1)
        seen["back"] = {"at": panda.rr_get_guest_instr_count(), **state(panda)}
        seen["mark"] = mark
        panda.run_monitor_cmd("replay_delete_break")
        panda.run_monitor_cmd("cont")
    panda.run_replay(f"{work}/first")


def listener():
    s = socket.create_server(("127.0.0.1", 0))

    def serve():
        while True:
            c, _ = s.accept()
            c.sendall(b"echo:" + c.recv(100))
            c.close()
    threading.Thread(target=serve, daemon=True).start()
    return s.getsockname()[1]


def live(panda, seen, work):
    port = listener()

    @panda.queue_blocking
    def drive():
        run = panda.run_serial_cmd
        seen["missing"] = refused(panda.go_live, "nosuch")
        seen["still"] = panda.run_monitor_cmd("info status")
        panda.go_live("point", cont=False)
        seen.update(state(panda))
        panda.run_monitor_cmd("cont")
        t = time.monotonic()
        seen["finished"] = panda.serial_console.expect(timeout=120)
        seen["finished_s"] = time.monotonic() - t
        # the image's date is months old: a time sync would step it in the middle of the measurement
        run("systemctl stop systemd-timesyncd")
        clock = "date +%s.%N; cut -d' ' -f1 /proc/uptime"
        t, a = time.monotonic(), run(clock)
        run("sleep 3", timeout=60)
        b, seen["host_s"] = run(clock), time.monotonic() - t
        seen["clocks_s"] = [float(y) - float(x) for x, y in zip(a.split(), b.split())]
        seen["disk"] = run("dd if=/dev/urandom of=/root/big bs=1M count=8 2>/dev/null; sync; "
                           "sha256sum /root/big; echo 3 > /proc/sys/vm/drop_caches; sha256sum /root/big; "
                           "cat /root/f", timeout=300).split()
        seen["net"] = run(f"bash -c 'exec 3<>/dev/tcp/10.0.2.2/{port}; echo hello >&3; cat <&3'", timeout=60)
        rtc = run("cat /sys/class/rtc/rtc0/since_epoch")       # debian's riscv64 kernel has none
        seen["rtc_s"] = "none" if "No such file" in rtc else float(rtc) - time.time()
        seen["process"] = run("sh -c 'echo child-$((6*7))'; dmesg | grep -ciE 'soft lockup|BUG:|rcu.*stall'")
        panda.go_live("rr-first")       # where the recording began: at the prompt
        seen["start"] = run("cat /root/f; echo start-$((6*7))")
        panda.end_analysis()
    panda.run()


def rerec(panda, seen, work):
    def end():
        panda.end_record()
        panda.wait_rr("off")

    @panda.queue_blocking
    def drive():
        panda.go_live("point", cont=False)
        panda.record(f"{work}/second")
        panda.wait_rr("record")
        panda.run_monitor_cmd("cont")
        seen["finished"] = panda.serial_console.expect(timeout=600)
        seen["go_live"] = refused(panda.go_live, "point")
        for _ in range(50):
            panda.run_monitor_cmd("stop")
            seen["at"], seen["save"] = panda.rr_get_guest_instr_count(), refused(panda.save_point, "in_recording")
            panda.run_monitor_cmd("cont")
            if not seen["save"]:
                break
            time.sleep(0.1)
        seen["output"] = panda.run_serial_cmd(AGAIN, timeout=600)
        end()
        panda.run_serial_cmd("while :; do echo busy >> /root/h; sync; done &")
        time.sleep(1)
        panda.record(f"{work}/third")
        panda.wait_rr("record")
        seen["third"] = panda.run_serial_cmd(AGAIN, timeout=600)
        end()
        panda.end_analysis()
    panda.run()


def rereplay(panda, seen, work, at):
    @panda.queue_blocking
    def drive():
        def paused():
            for _ in range(600):
                if "paused" in panda.run_monitor_cmd("info status"):
                    break
                time.sleep(0.1)
            return {"at": panda.rr_get_guest_instr_count(), **state(panda)}

        # nearest before these two in the image: a start snapshot and a point of the first recording
        targets = [LOW, at - 1000]
        seen["forward"], seen["backward"] = [], []
        for t in targets:
            seen["said"] = panda.run_monitor_cmd(f"replay_break {t}")
            panda.run_monitor_cmd("cont")
            seen["forward"].append(paused())
        panda.run_monitor_cmd("cont")
        while panda.rr_get_guest_instr_count() <= at:
            time.sleep(0.02)
        panda.run_monitor_cmd("stop")
        seen["before_seek"] = panda.rr_get_guest_instr_count()
        for t in targets[::-1]:
            seen["said"] += panda.run_monitor_cmd(f"replay_seek {t}", timeout=120)
            seen["backward"].insert(0, paused())
        seen["said"] += panda.run_monitor_cmd(f"replay_seek {at}", timeout=120)
        seen["back"] = paused()["at"]
        panda.run_monitor_cmd("replay_delete_break")
        panda.run_monitor_cmd("cont")
    panda.run_replay(f"{work}/second")
    seen["serial"] = panda.replay_serial.decode(errors="replace")


def third(panda, seen, work):
    panda.run_replay(f"{work}/third")
    seen["serial"] = panda.replay_serial.decode(errors="replace")


def child(mode, image, work, out):
    panda = Panda(generic=image, capabilities=["record"] if mode in ("record", "rerec") else None)
    seen = {}
    if mode in ("save", "many"):
        {"save": save, "many": many}[mode](panda, seen, work, json.load(open(f"{work}/record.json"))["syms"])
    elif mode == "rereplay":
        rereplay(panda, seen, work, json.load(open(f"{work}/rerec.json"))["at"])
    elif mode == "plain":
        count_exceptions(panda, seen)
        panda.run_replay(f"{work}/first")
        seen["serial"] = panda.replay_serial.decode(errors="replace")
    else:
        {"record": record, "live": live, "rerec": rerec, "third": third}[mode](panda, seen, work)
    with open(out, "w") as f:
        json.dump(seen, f, indent=1)


def main():
    image = sys.argv[1]
    work = sys.argv[2] if len(sys.argv) > 2 else tempfile.mkdtemp(prefix="golive-")
    r = {}
    for mode in ["record", "plain", "save", "many", "live", "rerec", "rereplay", "third"]:
        out = os.path.join(work, mode + ".json")
        t = time.monotonic()
        try:
            rc = subprocess.run([sys.executable, "-u", __file__, "--child", mode, image, work, out],
                                timeout=900).returncode
        except subprocess.TimeoutExpired:
            rc = "timeout"
        r[mode] = json.load(open(out)) if rc == 0 and os.path.exists(out) else {}
        print(f"{mode}: rc={rc} {time.monotonic() - t:.1f}s", flush=True)
    rec, plain, sav, mny, lv, again, last, busy = r.values()

    def near(x, y, slack):
        return x is not None and y is not None and abs(x - y) <= slack

    points = mny.get("points") or [{"at": 0}]
    clocks = lv.get("clocks_s") or [None, None]
    disk = lv.get("disk") or []
    checks = {
        "the recording ran": "recorded-42" in rec.get("output", ""),
        "the replay reaches its end": "recorded-42" in plain.get("serial", "") and bool(plain.get("n")),
        "a save with a disk request in flight is refused, with the reason":
            any(b and "disk request" in b for b in sav.get("busy", [])),
        "go_live in a replay is refused": "replaying" in (sav.get("go_live") or ""),
        "a save at a sync in the replay works, twice under one name": bool(sav) and sav.get("save", "") is None,
        "a name that is a number is refused: QEMU would take another snapshot's disk":
            "number" in (sav.get("number") or ""),
        "the replay with the saves ends as the one without":
            bool(plain) and [sav.get(k) for k in ("icount", "n", "digest")] == [plain.get(k) for k in ("icount", "n", "digest")],
        "the point is before the replay's end": 0 < sav.get("at", 0) < sav.get("icount", 0),
        "three saves one after another in one replay": len(points) == 3 and points[0]["at"] < points[1]["at"] < points[2]["at"],
        "going back to the first of them gives the same instruction count, registers and RAM":
            mny.get("before_seek", 0) > points[-1]["at"] > 0 and mny.get("back") == points[0],
        "the replay goes on from it to the same end, with the same exceptions":
            bool(mny.get("mark")) and mny["log"][mny["mark"]:] == [e for e in plain["log"] if e[0] > points[0]["at"]],
        "saving over root or a recording's start is refused":
            all(m and "choose another name" in m for m in sav.get("reserved", [None])),
        "an unknown snapshot is refused, and the guest runs on":
            "not present" in (lv.get("missing") or "") and "running" in lv.get("still", ""),
        "the live guest starts with the replay's registers": bool(lv.get("regs")) and lv["regs"] == sav.get("regs"),
        "the live guest starts with the replay's RAM": bool(lv.get("ram")) and lv["ram"] == sav.get("ram"),
        "the interrupted command finishes live": "recorded-42" in lv.get("finished", ""),
        "its sleep takes its time": near(lv.get("finished_s"), 1.5, 10) and lv["finished_s"] >= 0.9,
        "both guest clocks run at the host's rate": all(near(c, lv.get("host_s"), 1.0) for c in clocks),
        "the disk keeps what is written, before and after the point":
            len(disk) == 5 and disk[0] == disk[2] and disk[4] == "point",
        "a new connection out of the guest works": "echo:hello" in lv.get("net", ""),
        "new processes run, and the kernel has no complaint": lv.get("process", "").split() == ["child-42", "0"],
        "go_live while recording is refused": "recording" in (again.get("go_live") or ""),
        "a save while recording works": bool(again) and again.get("save", "") is None,
        "the hardware clock, if there is one, is right":
            near(lv["rtc_s"], 0, 1800) if lv.get("rtc_s", "none") != "none" else bool(lv) and json.load(open(image))["arch"] == "riscv64",
        "the recording's start snapshot goes live": "start-42" in lv.get("start", "") and "point" not in lv["start"],
        "a recording begun live at the point, in the middle of disk I/O, replays to its end":
            "recorded-42" in again.get("finished", "") and "again-42" in again.get("output", "") and
            "again-42" in last.get("serial", ""),
        "its replay had gone back to the snapshot saved while recording":
            last.get("before_seek", 0) > last.get("back", -1) == again.get("at"),
        "going back in it does not take a snapshot of the first recording: same registers and RAM as on the way there":
            sav.get("at", 0) > LOW and [p["at"] for p in last.get("forward", [])] == [LOW, again.get("at", 0) - 1000] and
            last["forward"] == last["backward"],
        "a second recording in that process, begun with the disk busy, replays to its end":
            "again-42" in again.get("third", "") and "again-42" in busy.get("serial", ""),
    }
    for k, ok in checks.items():
        print(f"  {'PASS' if ok else 'FAIL'} {k}")
    sys.exit(0 if all(checks.values()) else 1)


if __name__ == "__main__":
    if sys.argv[1] == "--child":
        child(*sys.argv[2:6])
    else:
        main()
