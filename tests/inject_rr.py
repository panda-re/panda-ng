"""Injected system calls and record/replay.

Run: panda-python tests/inject_rr.py <dir>/busybox-<arch>.json   (in a scratch directory: the
recording is written there; the machine is tests/testmachine.py's)

Checks:
- while a task is inside an injected call (a 2 s nanosleep injected into a busybox sleep, queued
  from its own nanosleep's entry), starting a recording is refused, with the reason;
- while a session's next() is running (before its first call goes out), starting a recording is
  refused too, and the session then completes;
- a thread killed (SIGKILL) inside an injected call blocks recording only until its saved
  registers are dropped (the orphan time, PANDA_INJECT_ORPHAN_MS: 3 s here);
- once the call is back (its registers restored), the recording starts;
- during the recording panda.inject is refused (InjectRefused, ERECORD), and a session queued
  before the recording started completes refused (or cancelled), never served;
- after the recording, sessions are accepted and served again.
"""
import argparse
import os
import sys
import threading
import time

from testlib import Checks, progress, skip_undeclared
from testmachine import Agent, Machine

PANDA_TEST = dict(area="inject", tier="guest", fixture="testmachine",
                  arches=["x86_64", "i386", "aarch64", "arm", "riscv32", "riscv64", "mipsel",
                          "mips", "mips64el", "mips64", "ppc", "ppc64", "ppc64le", "loongarch64"],
                  plugins=["syscalls2"],
                  timeout=600)

os.environ["PANDA_INJECT_ORPHAN_MS"] = "3000"      # read at the first session
ap = argparse.ArgumentParser()
ap.add_argument("image")
opt = ap.parse_args()
skip_undeclared(opt.image, PANDA_TEST)

m = Machine(opt.image)
panda = m.panda(capabilities=["record"])
arch = m.arch
BIG = arch in ("mips", "mips64", "ppc", "ppc64") and "64le" not in str(m.image.get("extra_args"))
C = Checks(arch)
agent = Agent(panda)
panda.load_plugin("syscalls2", {"load-info": False})

from pandare2.inject import syscall, InjectRefused, InjectTimeout  # noqa: E402
from pandare2.inject_numbers import NUMBERS  # noqa: E402

SLEEP = 3
st = dict(arm=False, session=None, inside=threading.Event(), done=threading.Event(), result=None,
          arms={})


def nanosleep(ctx, secs):
    """An injected sleep of @secs: (timespec bytes, the call given its address). nanosleep, or
    clock_nanosleep(CLOCK_MONOTONIC) with 64-bit fields where the ABI has only time64 calls
    (riscv32)"""
    if ctx.number("nanosleep") is not None:
        b = ctx.bits // 8
        return (secs.to_bytes(b, ctx.byteorder) + bytes(b),
                lambda ts: syscall("nanosleep", ts, 0))
    return secs.to_bytes(8, ctx.byteorder) + bytes(8), lambda ts: syscall("clock_nanosleep", 1, 0, ts, 0)


def long_call(ctx, secs=2, inside=None):
    ts = yield from ctx.alloc(4096)
    data, call = nanosleep(ctx, secs)
    yield from ctx.write(ts, data)
    (inside or st["inside"]).set()
    r = yield call(ts)
    return r


def enter(cpu, pc, callno):
    if not st["arm"] and not st["arms"]:
        return
    abi = panda.inject.abi(cpu)
    t = NUMBERS.get(abi or "", {})
    i = next((k for n, k in (("nanosleep", 1), ("clock_nanosleep", 3),
                             ("clock_nanosleep_time64", 3), ("clock_nanosleep_time32", 3))
              if n in t and t[n][0] == callno), None)
    if i is None:
        return
    try:
        b = bytes(panda.virtual_memory_read(cpu, panda.arch.get_arg(cpu, i, convention="syscall"), 8))
    except ValueError:
        return
    # tv_sec: 32- or 64-bit, in the guest's byte order
    sec = int.from_bytes(b[4:], "big") if BIG and b[:4] == bytes(4) else \
        int.from_bytes(b[:4], "big" if BIG else "little")
    if sec in st["arms"]:
        st["arms"].pop(sec)(cpu)
        return
    if sec != SLEEP or not st["arm"]:
        return
    st["arm"] = False
    s = panda.inject(long_call, cpu=cpu, timeout=60)
    s.done(lambda r, e: (st.update(result=(r, e)), st["done"].set()))


def ppp_on():
    st["ppp"] = f"enter{st.get('nppp', 0)}"
    st["nppp"] = st.get("nppp", 0) + 1
    panda.ppp("syscalls2", "on_all_sys_enter", name=st["ppp"])(enter)


def ppp_off():
    # a mutating callback refuses a recording by itself (pandare2)
    if st.get("ppp"):
        panda.disable_ppp(st.pop("ppp"))


ppp_on()


def try_record(name):
    try:
        panda.record(name)
        return None
    except Exception as e:
        return e


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    # a session whose next() is running: no recording starts under it
    n = dict(in_next=threading.Event(), go=threading.Event(), ev=threading.Event())

    def slow(ctx):
        n["in_next"].set()
        n["go"].wait(30)                    # next() runs (host side) until the record attempt
        pid = yield syscall("getpid")
        return pid

    def arm_slow(cpu):
        panda.inject(slow, cpu=cpu, timeout=60).done(
            lambda r, e: (n.update(r=r, e=e), n["ev"].set()))
    st["arms"][4] = arm_slow
    agent.run("sleep 4 > /dev/null 2>&1 & echo started")
    ok = n["in_next"].wait(60)
    C.check("a session's next() is running", ok)
    if ok:
        ppp_off()
        err = try_record("inject-rr")   # the engine's reason ("... choosing a call") on stderr
        ppp_on()
        n["go"].set()
        C.check("record refused while a session's next() runs", err is not None, repr(err))
        C.check("that session then completes", n["ev"].wait(60) and n.get("e") is None and
                isinstance(n.get("r"), int), f"{n.get('r')!r} {n.get('e')!r}")
    # a thread killed inside an injected call: recording waits for the orphan time, no longer
    k = dict(inside=threading.Event(), ev=threading.Event())

    def arm_kill(cpu):
        panda.inject(lambda ctx: long_call(ctx, 20, k["inside"]), cpu=cpu, timeout=9).done(
            lambda r, e: (k.update(e=e), k["ev"].set()))
    st["arms"][5] = arm_kill
    agent.run("sh -c 'echo $$ > /tmp/k.pid; exec sleep 5' > /dev/null 2>&1 & echo started")
    ok = k["inside"].wait(60)
    C.check("killed: a thread is inside an injected 20 s nanosleep", ok)
    if ok:
        time.sleep(0.3)
        agent.run("kill -9 $(cat /tmp/k.pid)")
        k["ev"].wait(60)
        C.check("killed: the session times out", isinstance(k.get("e"), InjectTimeout),
                repr(k.get("e")))
        t = time.monotonic()
        while panda.inject.stats()["held"] and time.monotonic() - t < 60:
            time.sleep(0.2)
        s = panda.inject.stats()
        C.check("killed: its registers are dropped within the orphan time",
                s["held"] == 0 and s["leaked"] >= 1, str(s))
    st["arm"] = True
    agent.run(f"sleep {SLEEP} > /dev/null 2>&1 & echo started")
    ok = st["inside"].wait(60 + SLEEP)
    C.check("a session is inside its injected nanosleep", ok)
    # a mutating callback refuses a recording by itself (pandare2): this one's work is done
    ppp_off()
    time.sleep(0.3)
    held = panda.inject.stats()["held"]
    err = try_record("inject-rr")
    # (the engine's reason, "... inside an injected system call ...", is on stderr)
    C.check("record refused while a task is inside an injected call",
            held == 1 and err is not None, f"held {held}: {err!r}")
    C.check("the session completes", st["done"].wait(60) and st["result"][1] is None,
            repr(st["result"]))
    stats = panda.inject.stats()
    progress(f"inject_rr: after the session: {stats}")
    C.check("no thread is inside an injected call now", stats["held"] == 0, str(stats))
    # an address space that never runs: queued, never served
    early = {}
    ev = threading.Event()
    panda.inject(lambda ctx: (yield syscall("getpid")), asid=0x1230000, timeout=60).done(
        lambda r, e: (early.update(r=r, e=e), ev.set()))
    err = try_record("inject-rr")
    C.check("record starts once the call is back", err is None, repr(err))
    if err is None:
        panda.wait_rr("record") if hasattr(panda, "wait_rr") else time.sleep(2)
        refused = None
        t = time.monotonic()
        while time.monotonic() - t < 20:
            try:
                panda.inject(lambda ctx: (yield syscall("getpid")), asid=0x1230000, timeout=1)
            except InjectRefused as e:
                refused = e
                break
            time.sleep(0.05)
        C.check("panda.inject during the recording: InjectRefused (ERECORD)",
                refused is not None and refused.status == -4 and
                "record/replay" in str(refused), repr(refused))
        st_, out = agent.run("echo alive")
        C.check("the guest runs on while recording", out.strip() == b"alive", repr(out))
        ev.wait(30)
        C.check("a session queued before the recording is not served",
                early.get("e") is not None and early["e"].status in (-4, -3), repr(early))
        panda.end_record()
        t = time.monotonic()
        after = None
        while time.monotonic() - t < 20:
            try:
                after = panda.inject(lambda ctx: (yield syscall("getpid")), cpu=None,
                                     asid=0x1230000, timeout=0.1)
                break
            except InjectRefused:
                time.sleep(0.05)
        C.check("after the recording, sessions are accepted", after is not None)
    panda.end_analysis()


panda.run()
rc = C.report(f"inject_rr {arch}")
for f in os.listdir("."):
    if f.startswith("inject-rr"):
        os.unlink(f)
sys.exit(rc)
