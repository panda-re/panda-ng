"""Injected system calls: panda.inject on a test machine.

Run: panda-python tests/inject.py <dir>/busybox-<arch>.json [--smp N] [--stress N] [--json OUT]
(the machine is tests/testmachine.py's)

A sleeping task (every arch with an injector): a busybox `sleep` runs with its pid in a file. From
the syscalls2 entry callback of its nanosleep (clock_nanosleep), a session is queued for its
address space; it runs at the task's next user-mode boundary, HyDE's way: getpid and getppid, an
anonymous mapping, a path written into it, openat/read of a file the test wrote, write() of those
bytes to the task's own stdout, close, and an openat that fails (ENOENT, with check=True raising
in the generator). Checks:
- the session's results: the pid is the sleep's, the bytes are the file's, ENOENT is -2;
- the sleep then exits 0, and its stdout holds the bytes the injected write() wrote;
- a fork-like call is refused inside the generator.
Threads inside a long injected call (a nanosleep injected into other sleeps the same way):
- killed (SIGKILL) inside it: the session times out, the saved registers are dropped once the
  orphan time (PANDA_INJECT_ORPHAN_MS, 3 s here) has passed (stats: leaked), and nothing stays
  held or queued;
- cancelled inside it: done(ECANCELED) runs only once the thread is back with its registers, and
  the sleep exits 0;
- 40 sessions for an address space that never runs expire at once while the call returns: all
  end InjectTimeout and the engine goes on.

Sessions at a user-mode boundary (the arches with a tests/programs/inject_target.c build): the
program spins in user mode with two copies of a value in registers (and, unless --no-signals, a
timer signal whose handler longjmps). Sessions by address space, from this thread, another Python
thread and a kernel-mode callback (asid_changed), each getpid + getppid + gettid; and the HyDE
sequence again. The engine refuses fork-like calls by number, for C callers too: clone by number
through panda.inject, and through panda_inject_submit() directly, end with EFORK and the program
untouched. Checks: every session completes (OK, or abandoned by the program's longjmp), the
pids are the program's, no register of the program changes (its two copies never differ), it
exits 0 with its memory intact, an address space that never runs times out, and the guest console
shows no oops, BUG or signal.
"""
import argparse
import os
import base64
import gzip
import json
import random
import re
import sys
import threading
import time

from testlib import Checks, progress
from testmachine import Agent, Machine

PANDA_TEST = dict(area="inject", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "riscv64", "arm", "i386", "mipsel", "mips",
                          "mips64el", "mips64", "ppc", "ppc64"],
                  plugins=["syscalls2", "hypercaller"],
                  variants=dict(smp=[1, 4], intel=dict(values=[False, True], arches=["x86_64"])),
                  timeout=900)

MAGIC = 0x46525431
BAD = re.compile(r"(Oops|BUG:|Kernel panic|Unable to handle|general protection|segfault|"
                 r"Internal error|Call Trace|PT SIGNAL)", re.I)
DEBUG = bool(__import__("os").environ.get("INJECT_TEST_DEBUG"))
MARK = b"injected-read-%d\n" % random.Random().randrange(10**9)

ORPHAN_MS = 3000
os.environ["PANDA_INJECT_ORPHAN_MS"] = str(ORPHAN_MS)     # read at the first session
ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
ap.add_argument("--stress", type=int, default=200)
ap.add_argument("--intel", action="store_true")
ap.add_argument("--no-signals", action="store_true")
ap.add_argument("--json")
opt = ap.parse_args()

m = Machine(opt.image, smp=opt.smp, intel=opt.intel)
panda = m.panda()
arch = m.arch
prog = "ppc64le" if arch == "ppc64" and "64le" in str(m.image.get("extra_args")) else arch
nosig = opt.no_signals or arch in ("mips", "mipsel")
C = Checks(arch)
agent = Agent(panda)
panda.load_plugin("syscalls2", {"load-info": False})

from programs.inject_programs import PROGRAMS  # noqa: E402
from pandare2.inject import (syscall, InjectFailed, InjectRefused, InjectTimeout,  # noqa: E402
                             InjectAbandoned, InjectCancelled, EFORK)
from pandare2.inject_numbers import NUMBERS  # noqa: E402

st = dict(lock=threading.Lock(), sleeper=None,
          pt_asid=None, ready=threading.Event(), done=threading.Event(), done_args=None,
          counts={}, outstanding=0, alldone=threading.Event(), k_budget=0, kb_budget=0, pids=set(),
          fork_refused=None, arms={})


def hyde(path, want_fork_refusal=False):
    """HyDE's demo: getpid, a buffer, open/read a file, write it to the task's stdout"""
    def gen(ctx):
        out = {}
        out["pid"] = yield syscall("getpid")
        out["ppid"] = yield syscall("getppid")
        buf = yield from ctx.alloc(4096)
        out["buf"] = buf
        yield from ctx.write(buf, path.encode() + b"\0")
        fd = yield syscall("openat", -100, buf, 0, check=True)
        n = yield syscall("read", fd, buf + 256, 200)
        out["data"] = (yield from ctx.read(buf + 256, n)) if n > 0 else b""
        out["wrote"] = yield syscall("write", 1, buf + 256, max(n, 0))
        yield syscall("close", fd)
        yield from ctx.write(buf, b"/nonexistent/inject\0")
        try:
            yield syscall("openat", -100, buf, 0, check=True)
            out["enoent"] = "opened"
        except InjectFailed as e:
            out["enoent"] = -e.errno
        if want_fork_refusal:
            try:
                yield syscall("fork")
                out["fork"] = "injected"
            except InjectRefused:
                out["fork"] = "refused"
        return out
    return gen


SLEEP = 3       # the sleep's seconds: how its nanosleep is told from the agent's polls


def sleep_ts(cpu, callno):
    """The timespec argument if callno is a nanosleep of this ABI, else None"""
    abi = panda.inject.abi(cpu)
    if abi is None:
        return None
    t = NUMBERS[abi]
    for name, i in (("nanosleep", 0), ("clock_nanosleep", 2), ("clock_nanosleep_time64", 2),
                    ("clock_nanosleep_time32", 2)):
        if name in t and t[name][0] == callno:
            return panda.arch.get_arg(cpu, i + 1, convention="syscall")
    return None


def is_our_sleep(cpu, callno, secs=SLEEP):
    ts = sleep_ts(cpu, callno)
    if ts is None:
        return False
    try:
        b = bytes(panda.virtual_memory_read(cpu, ts, 8))
    except ValueError:
        return False
    # tv_sec, 32- or 64-bit, either byte order
    return secs in (int.from_bytes(b[:4], "little"), int.from_bytes(b[:4], "big"),
                    int.from_bytes(b[4:], "big"))


@panda.ppp("syscalls2", "on_all_sys_enter")
def enter(cpu, pc, callno):
    for secs, fn in list(st["arms"].items()):
        if is_our_sleep(cpu, callno, secs):
            del st["arms"][secs]
            fn(cpu)
    h = st["sleeper"]
    if h is None or "session" in h or not is_our_sleep(cpu, callno):
        return
    try:
        # the task's address space: served when it is back in user mode from this call
        s = panda.inject(hyde("/tmp/inj.txt", want_fork_refusal=True), cpu=cpu, timeout=30)
    except Exception as e:
        h["error"] = e
        h["event"].set()
        st["sleeper"] = None
        return
    h["session"] = s
    s.done(lambda r, e: (h.update(result=r, error=e), h["event"].set()))


@panda.hypercall(MAGIC, mutates=True)
def hc(cpu):
    op, a, b = (panda.arch.get_arg(cpu, i, convention="syscall") for i in range(2, 5))
    if op == 1:                                          # READY
        st["pt_asid"] = panda.current_asid(cpu)
        st["ready"].set()
    elif op == 2:                                        # DONE
        st["done_args"] = (a, b)
        st["done"].set()
    panda.guest.set_retval(cpu, 0)


def count(ctx, what):
    with st["lock"]:
        st["counts"].setdefault(ctx, {}).setdefault(what, 0)
        st["counts"][ctx][what] += 1


def ids(ctx):
    pid = yield syscall("getpid")
    ppid = yield syscall("getppid")
    tid = yield syscall("gettid")
    return pid, ppid, tid


def submit(ctx):
    with st["lock"]:
        st["outstanding"] += 1
        st["alldone"].clear()

    def done(r, e):
        if e is None:
            with st["lock"]:
                st["pids"].add(r[0])
            count(ctx, "ok")
        else:
            count(ctx, type(e).__name__)
        with st["lock"]:
            st["outstanding"] -= 1
            if st["outstanding"] == 0:
                st["alldone"].set()
    try:
        panda.inject(ids, asid=st["pt_asid"], timeout=30).done(done)
    except Exception as e:
        count(ctx, "refused:" + type(e).__name__)
        with st["lock"]:
            st["outstanding"] -= 1
            if st["outstanding"] == 0:
                st["alldone"].set()


@panda.cb_asid_changed(name="kctx", enabled=False)
def kctx(cpu, old, new):
    if st["k_budget"] > 0 and st["pt_asid"] is not None:
        st["k_budget"] -= 1
        submit("kernel-callback")
    return False


@panda.cb_start_block_exec(name="kblock", enabled=False)
def kblock(cpu, tb):
    # kernel mode, anywhere: interrupts, softirqs, spinlocks held, the scheduler
    if st["kb_budget"] <= 0:
        panda.disable_callback("kblock")    # a Python call per block stalls the guest
        return
    if panda.in_kernel_mode(cpu):
        st["kb_budget"] -= 1
        submit("kernel-block")
        if st["kb_budget"] == 0:
            panda.disable_callback("kblock")


def other_thread(n):
    for _ in range(n):
        submit("other-thread")
        time.sleep(0.002)


def sleeper():
    """A session in a busybox sleep's address space, queued from its nanosleep's entry"""
    agent.run(f"printf '{MARK.decode().strip()}\\n' > /tmp/inj.txt")
    h = dict(event=threading.Event())
    st["sleeper"] = h
    agent.run(f"(sh -c 'echo $$ > /tmp/sleep.pid; exec sleep {SLEEP}' > /tmp/sleep.out 2>&1 "
              "< /dev/null; echo exit=$? >> /tmp/sleep.out) &")
    ok = h["event"].wait(120)
    C.check("sleeper: a session ran in the sleep's address space", ok, "no session")
    if not ok:
        return
    st_, out = agent.run(f"sleep 1; cat /tmp/sleep.pid; echo ==; cat /tmp/sleep.out")
    st["sleeper"] = None
    pidtxt, _, sout = out.partition(b"==\n")
    progress(f"inject: sleeper: {h.get('result')} error {h.get('error')!r}; stdout {sout!r}")
    r, e = h.get("result"), h.get("error")
    C.check("sleeper: the session completed", e is None and r is not None, repr(e))
    if r:
        try:
            pid = int(pidtxt.strip())
        except ValueError:
            pid = None
        C.check("sleeper: getpid is the sleep's pid", r["pid"] == pid, f"{r['pid']} != {pid}")
        C.check("sleeper: read() returned the file's bytes", r["data"] == MARK, repr(r["data"]))
        C.check("sleeper: write() wrote them to the task's stdout", r["wrote"] == len(MARK) and
                MARK in sout, f"{r['wrote']} {sout!r}")
        C.check("sleeper: a failing openat gives -ENOENT (check=True raised in the generator)",
                r["enoent"] == -2, str(r["enoent"]))
        C.check("sleeper: fork is refused in the generator", r.get("fork") == "refused",
                str(r.get("fork")))
    C.check("sleeper: the sleep exits 0", b"exit=0" in sout, repr(sout))


def long_call(secs, inside, extra=None):
    """A nanosleep of @secs injected into the task; @inside is set just before it goes out"""
    def gen(ctx):
        ts = yield from ctx.alloc(4096)
        b = ctx.bits // 8
        order = "big" if prog in ("mips", "mips64", "ppc", "ppc64") else "little"
        yield from ctx.write(ts, secs.to_bytes(b, order) + bytes(b))
        if extra:
            extra()
        inside.set()
        r = yield syscall("nanosleep", ts, 0)
        return r
    return gen


def guest_sleep(secs, pidfile):
    agent.run(f"(sh -c 'echo $$ > {pidfile}; exec sleep {secs}' > {pidfile}.out 2>&1 "
              f"< /dev/null; echo exit=$? >> {pidfile}.out) &")


def wait_stats(pred, secs):
    t = time.monotonic()
    while time.monotonic() - t < secs:
        s = panda.inject.stats()
        if pred(s):
            return s
        time.sleep(0.1)
    return panda.inject.stats()


def long_calls():
    """Threads inside a long injected call: killed, cancelled, and a burst of expiries"""
    # killed inside the call
    k = dict(inside=threading.Event(), ev=threading.Event())

    def arm_kill(cpu):
        # served once the sleep is back from its own 5 s: the timeout counts from now
        s = panda.inject(long_call(20, k["inside"]), cpu=cpu, timeout=9)
        s.done(lambda r, e: (k.update(r=r, e=e), k["ev"].set()))
    leaked0 = panda.inject.stats()["leaked"]
    st["arms"][5] = arm_kill
    guest_sleep(5, "/tmp/kill.pid")
    ok = k["inside"].wait(60)
    C.check("killed: a thread is inside an injected 20 s nanosleep", ok)
    if ok:
        time.sleep(0.3)
        agent.run("kill -9 $(cat /tmp/kill.pid)")
        C.check("killed: the session times out", k["ev"].wait(60) and
                isinstance(k.get("e"), InjectTimeout), repr(k.get("e")))
        s = wait_stats(lambda s: s["held"] == 0 and s["queued"] == 0, 60)
        C.check("killed: the dead thread's registers are dropped (nothing held or queued)",
                s["held"] == 0 and s["queued"] == 0 and s["leaked"] == leaked0 + 1, str(s))
    # cancelled inside the call
    c = dict(inside=threading.Event(), ev=threading.Event())

    def done_c(r, e):
        c.update(r=r, e=e, held=panda.inject.stats()["held"], t=time.monotonic())
        c["ev"].set()

    def arm_cancel(cpu):
        c["s"] = panda.inject(long_call(2, c["inside"]), cpu=cpu, timeout=60)
        c["s"].done(done_c)
    st["arms"][6] = arm_cancel
    guest_sleep(6, "/tmp/cancel.pid")
    ok = c["inside"].wait(60)
    C.check("cancelled: a thread is inside an injected 2 s nanosleep", ok)
    if ok:
        time.sleep(0.3)
        t0 = time.monotonic()
        c["s"].cancel()
        got = c["ev"].wait(60)
        C.check("cancelled: done(ECANCELED) once the thread is back with its registers",
                got and isinstance(c.get("e"), InjectCancelled) and c.get("held") == 0,
                f"{c.get('e')!r} held {c.get('held')} after {c.get('t', t0) - t0:.2f} s")
        _, out = agent.run("sleep 7; cat /tmp/cancel.pid.out")
        C.check("cancelled: the sleep exits 0", b"exit=0" in out, repr(out))
    # 40 expiries at once while an injected call returns
    b = dict(inside=threading.Event(), ev=threading.Event(), res=[])
    lk = threading.Lock()

    def burst():
        for _ in range(40):
            panda.inject(lambda ctx: (yield syscall("getpid")), asid=0x1230000 + 0x1000,
                         timeout=1.0).done(lambda r, e: (lk.acquire(), b["res"].append(e),
                                                         lk.release()))

    def arm_burst(cpu):
        panda.inject(long_call(1, b["inside"], burst), cpu=cpu, timeout=30).done(
            lambda r, e: (b.update(r=r, e=e), b["ev"].set()))
    st["arms"][8] = arm_burst
    guest_sleep(8, "/tmp/burst.pid")
    ok = b["ev"].wait(90)
    t = time.monotonic()
    while len(b["res"]) < 40 and time.monotonic() - t < 30:
        time.sleep(0.1)
    C.check("burst: 40 expiries and a returning call: all end",
            ok and b.get("e") is None and len(b["res"]) == 40 and
            all(isinstance(e, InjectTimeout) for e in b["res"]),
            f"{b.get('e')!r}, {len(b['res'])} ended")


def forks(asid):
    """fork-like calls by number: refused by the engine, through pandare2 and from C"""
    abi = None

    def by_number(ctx):
        nonlocal abi
        abi = ctx.abi
        yield syscall(ctx.number("clone"))      # a number: pandare2 doesn't look at it
        return "injected"
    try:
        r = panda.inject(by_number, asid=asid, timeout=30).result(60)
        C.check("clone by number: refused by the engine (EFORK)", False, repr(r))
    except InjectRefused as e:
        C.check("clone by number: refused by the engine (EFORK)", e.status == EFORK, repr(e))
    if abi is None:
        return
    # the C API, no pandare2 session: next() gives clone, done() gets the status
    ffi, lib = panda.ffi, panda.libpanda
    nr = NUMBERS[abi]["clone"][0]
    box = dict(ev=threading.Event(), calls=[])

    def c_next(opaque, cpu, step, call):
        box["calls"].append(step.calls)
        if step.calls:
            return 0                            # DONE: a call went out after all
        call.nr = nr
        call.nargs = 5
        return 1                                # CALL

    def c_done(opaque, sid, status):
        box["status"] = status
        box["ev"].set()
    nxt = ffi.callback("int(void *, CPUState *, PandaInjectStep *, PandaInjectCall *)", c_next)
    done = ffi.callback("void(void *, uint64_t, int)", c_done)
    sid = ffi.new("uint64_t *")
    q = lib.panda_inject_submit(0, asid, 30 * 10**9, nxt, done, ffi.NULL, sid)
    ok = q == 1 and box["ev"].wait(60)
    C.check("clone from C (panda_inject_submit): refused by the engine (EFORK)",
            ok and box.get("status") == EFORK and box["calls"] == [0],
            f"submit {q} status {box.get('status')} next() calls {box['calls']}")


def boundary():
    """Sessions by address space into a spinning program"""
    agent.put("/tmp/pt", gzip.decompress(base64.b64decode(PROGRAMS[prog])))
    secs = 8 + opt.stress // 100
    agent.run(f"(/tmp/pt /tmp {secs} spin {'nosig' if nosig else 'sig'} > /tmp/pt.out 2>&1; "
              "echo exit=$? >> /tmp/pt.out) &")
    if not st["ready"].wait(120):
        C.check("program ready", False, "no READY hypercall")
        return
    asid = st["pt_asid"]
    progress(f"inject: program asid {asid:#x}")
    s = panda.inject(hyde("/tmp/inj.txt"), asid=asid, timeout=30)
    try:
        r = s.result(120)
        C.check("boundary: the HyDE sequence (getpid, mmap, openat, read, write, close)",
                r["data"] == MARK and r["enoent"] == -2 and r["wrote"] == len(MARK), str(r))
        pid0 = r["pid"]
    except InjectAbandoned:
        C.check("boundary: the HyDE sequence", True)    # a longjmp took the thread: retry
        pid0 = panda.inject(ids, asid=asid).result(120)[0]
    except Exception as e:
        C.check("boundary: the HyDE sequence", False, repr(e))
        pid0 = None
    forks(asid)
    try:
        panda.inject(ids, asid=0x1230000, timeout=0.2).result(60)
        C.check("an address space that never runs: InjectTimeout", False, "completed")
    except InjectTimeout:
        C.check("an address space that never runs: InjectTimeout", True)

    t = time.monotonic()
    third = max(1, opt.stress // 3)
    st["k_budget"] = third // 2
    st["kb_budget"] = third - third // 2
    panda.enable_callback("kctx")
    panda.enable_callback("kblock")
    th = threading.Thread(target=other_thread, args=(third,))
    th.start()
    for _ in range(third):
        submit("blocking-thread")
        time.sleep(0.001)
    th.join()
    if not st["alldone"].wait(300):
        C.check("stress: every session completed", False, f"{st['outstanding']} outstanding")
    panda.disable_callback("kctx")
    panda.disable_callback("kblock")
    progress(f"inject: stress {time.monotonic() - t:.1f}s {json.dumps(st['counts'])} "
             f"engine {panda.inject.stats()}")
    C.check("stress: every session completed", st["outstanding"] == 0, str(st["outstanding"]))
    bad = sum(n for c in st["counts"].values() for k, n in c.items()
              if k not in ("ok", "InjectAbandoned"))
    C.check("stress: every session OK (or abandoned by the program's longjmp)", bad == 0,
            json.dumps(st["counts"]))
    C.check("stress: every getpid is the program's", st["pids"] <= {pid0}, str(st["pids"]))
    C.check("stress: sessions from kernel mode were made",
            "kernel-callback" in st["counts"] or "kernel-block" in st["counts"],
            str(list(st["counts"])))
    if not st["done"].wait(secs * 6 + 60):
        C.check("program finished", False, "no DONE hypercall")
    else:
        mism, badb = st["done_args"]
        C.check("program: no register changed under it", mism == 0, str(mism))
        C.check("program: its memory is intact", badb == 0, str(badb))
    time.sleep(0.5)
    st_, out = agent.run("cat /tmp/pt.out")
    C.check("program exits 0", b"exit=0" in out, out.decode(errors="replace")[-300:])


@panda.queue_blocking
def drive():
    try:
        m.revert(panda, agent)
        sleeper()
        long_calls()
        if prog in PROGRAMS:
            boundary()
        else:
            progress(f"inject: no inject_target build for {prog}: boundary sessions skipped")
    except Exception as e:
        import traceback
        C.check("the checks ran to the end", False, repr(e))
        progress("inject: " + traceback.format_exc().replace("\n", " | ")[-800:])
    progress(f"inject: engine stats {panda.inject.stats()}")
    st_, out = agent.run("echo alive")
    C.check("the guest runs on", out.strip() == b"alive", repr(out))
    con = m.console_tail(n=1 << 20)
    hits = [ln for ln in con.splitlines() if BAD.search(ln)]
    C.check("guest console: no oops, BUG or segfault", not hits, " | ".join(hits[:3]))
    panda.end_analysis()


panda.run()
rc = C.report(f"inject {arch} smp{opt.smp}")
if opt.json:
    with open(opt.json, "w") as f:
        json.dump(dict(arch=arch, smp=opt.smp, counts=st["counts"],
                       results={k: v[0] for k, v in C.results.items()}), f, indent=1)
sys.exit(rc)
