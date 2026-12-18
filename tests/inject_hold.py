"""panda.inject's entry hold on a test machine: tasks held at their own system call, the call then
made as it was, with changed arguments, or skipped with a chosen value. HyDE's policy programs
(no_root_socks, untrusted_root, file_access_log, an sbom-like one) as acceptance tests.

Run: panda-python tests/inject_hold.py <dir>/busybox-<arch>.json [--smp N]
(the machine is tests/testmachine.py's)

- no_root_socks: socket(AF_INET) by root is skipped with -EACCES (wget/nc say so);
- untrusted_root: root's execve of a program under /tmp is skipped with -EPERM (the shell says
  126); other programs run;
- file_access_log: every open(at) is held, its path read and the call resumed: the log has the
  file a `cat` opened, and cat prints it;
- sbom: every execve's path is recorded, and the programs run;
- ctx.set_arg: write's buffer and count changed (`echo hello-hold` writes "hold\n" first);
- finish with the task's own call (HyDE's yield_and_finish): a `dd`'s read is made as an
  injected call, its buffer upper-cased, and its value left as the read's;
- panda.inject.skip / set_args from a syscalls2 entry callback: kill(31337, 0) succeeds, and
  kill(31338, 0) is made as kill(1, 0);
- signals: a sleep held (an injected 1 s nanosleep, then its own) is stopped and continued
  during both: it exits 0, and its own call's restart is delivered RESUMED, not held again;
- exit: a sleep killed while held in an injected call: the session ends (timeout or abandoned),
  and its registers are dropped (PANDA_INJECT_ORPHAN_MS);
- afterwards nothing is held or queued, the coopt entry callback is unsubscribed, the guest runs
  on and its console shows no oops.
"""
import argparse
import os
import re
import struct
import sys
import threading
import time

os.environ.setdefault("PANDA_INJECT_ORPHAN_MS", "3000")

from testlib import Checks, progress, skip_undeclared  # noqa: E402
from testmachine import Agent, Machine  # noqa: E402

PANDA_TEST = dict(area="inject", tier="guest", fixture="testmachine",
                  arches=["x86_64", "i386", "aarch64", "riscv32", "riscv64", "mipsel",
                          "mips", "mips64el", "mips64", "ppc", "ppc64", "ppc64le", "loongarch64"],
                  plugins=["syscalls2", "hypercaller"],
                  variants=dict(smp=dict(values=[1, 4],
                                         arches=["x86_64", "i386", "aarch64", "arm", "riscv32",
                                                 "riscv64", "mipsel", "mips", "ppc", "ppc64",
                                                 "ppc64le", "loongarch64"])),
                  timeout=900)

BAD = re.compile(r"(Oops|BUG:|Kernel panic|Unable to handle|general protection|segfault|"
                 r"Internal error|Call Trace)", re.I)
EACCES, EPERM = 13, 1
SLEEPS = ["nanosleep", "clock_nanosleep", "clock_nanosleep_time64", "clock_nanosleep_time32"]

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
opt = ap.parse_args()
# arm: the engine never holds an AArch32 SVC entry (panda.inject.hold refuses it), so no policy
# here can run
skip_undeclared(opt.image, PANDA_TEST, {"arm": "AArch32 SVC entries are never held"})

m = Machine(opt.image, smp=opt.smp)
panda = m.panda()
C = Checks(m.arch)
agent = Agent(panda)
panda.load_plugin("syscalls2", {"load-info": False})

from pandare2.inject import (syscall, In, Out, Decline, InjectError,  # noqa: E402
                             InjectCancelled)


def cstr(ctx, addr, limit=512):
    """``s = yield from cstr(ctx, addr)``: a NUL-terminated string of the task's"""
    out = b""
    while len(out) < limit:
        k = min(64, 4096 - (addr & 4095))
        b = yield from ctx.read(addr, k)
        if b"\0" in b:
            return out + b[:b.index(b"\0")]
        out += b
        addr += k
    return out


def timespec(ctx, secs, nsecs=0, bits=None):
    w = ">" if ctx.byteorder == "big" else "<"
    return In(struct.pack(w + ("qq" if (bits or ctx.bits) == 64 else "ii"), secs, nsecs))


def arg(cpu, i):
    """Argument i (0-5) of the call at a syscalls2 entry (get_arg's 0 is the number)"""
    return panda.arch.get_arg(cpu, i + 1, convention="syscall")


def read_raw(cpu, addr, n):
    try:
        return bytes(panda.virtual_memory_read(cpu, addr, n))
    except ValueError:
        return b"\0" * n


def read_str(cpu, addr, n=64):
    try:
        return bytes(panda.virtual_memory_read(cpu, addr, n)).split(b"\0")[0]
    except ValueError:
        return b""


class Policy:
    """A HyDE-style program: every matching call held (coopt(before_syscall=True), re-armed
    after each)"""

    def __init__(self, match, gen, predicate=None):
        self.match, self.gen, self.pred = match, gen, predicate
        self.runs, self.errors, self.stopped = 0, [], False
        self.c = None
        self._arm()

    def _arm(self):
        self.c = panda.inject.coopt(self.match, self.gen, predicate=self.pred, timeout=30,
                                    before_syscall=True)
        self.c.done(self._done)

    def _done(self, v, e):
        self.runs += 1
        if e is not None and not isinstance(e, (Decline, InjectCancelled)):
            self.errors.append(e)
        if not self.stopped:
            self._arm()

    def stop(self):
        self.stopped = True
        self.c.cancel()


def no_root_socks(ctx):
    uid = yield syscall("getuid")
    if uid == 0:
        ctx.skip(-EACCES)


def untrusted_root(ctx):
    path = yield from cstr(ctx, ctx.call.args[0])
    uid = yield syscall("getuid")
    if uid == 0 and path.startswith(b"/tmp/"):
        ctx.skip(-EPERM)


def file_access_log(log):
    def gen(ctx):
        i = 1 if ctx.call.name == "openat" else 0
        log.append((yield from cstr(ctx, ctx.call.args[i])))
    return gen


def sbom(found):
    def gen(ctx):
        found.add((yield from cstr(ctx, ctx.call.args[0])))
    return gen


def upper_read(rets):
    """HyDE's yield_and_finish: the task's read of /tmp/yf.txt made as an injected call, its
    data changed; other reads made as they were"""
    def gen(ctx):
        fd = ctx.call.args[0]
        link = Out(256)
        n = yield syscall("readlinkat", -100, In(f"/proc/self/fd/{fd}"), link, 256)
        if n <= 0 or not link.data[:n].endswith(b"/tmp/yf.txt"):
            return
        ret = yield ctx.original()
        if 0 < ret < 4096:
            data = yield from ctx.read(ctx.call.args[1], ret)
            yield from ctx.write(ctx.call.args[1], data.upper())
        ctx.skip(ret)
        rets.append(ret)
    return gen


def sleeps(secs):
    def pred(cpu, callno):
        for i in (0, 2):
            b = read_raw(cpu, arg(cpu, i), 8)
            if secs in (b[0], b[3], b[7]):
                return True
        return False
    return pred


def inet_socket(cpu, callno):
    """socket(AF_INET, ...), or i386's socketcall(SYS_SOCKET, {AF_INET, ...}) (glibc's)"""
    if arg(cpu, 0) == 2:
        return True
    if arg(cpu, 0) != 1:
        return False
    b = read_str(cpu, arg(cpu, 1), 4) + b"\0" * 4
    return b[0] == 2 and b[1:4] == b"\0\0\0"


def held_sleep(inject_secs):
    def gen(ctx):
        if ctx.number("nanosleep") is None:     # riscv32: time64 calls only
            r = yield syscall("clock_nanosleep", 1, 0, timespec(ctx, inject_secs, bits=64), 0)
        else:
            r = yield syscall("nanosleep", timespec(ctx, inject_secs), 0)
        return r
    return gen


def wait_result(c, t=90):
    try:
        return c.result(t), None
    except Exception as e:
        c.cancel()
        return None, e


# a syscalls2 entry callback: pure-policy entry points and RESUMED entries
direct = {"skipped": 0, "set": 0, "resumed": 0, "err": [], "n": 0, "kills": []}
KILL = {}


@panda.ppp("syscalls2", "on_all_sys_enter", name="hold_test_entry")
def on_entry(cpu, pc, callno):
    direct["n"] += 1
    if panda.inject.entry_resumed():
        direct["resumed"] += 1
        return
    abi = panda.inject.abi(cpu)
    if abi not in KILL:
        from pandare2.inject_numbers import NUMBERS
        KILL[abi] = NUMBERS.get(abi, {}).get("kill", (None,))[0]
    if callno == KILL[abi]:
        direct["kills"].append((arg(cpu, 0), arg(cpu, 1)))
    if callno != KILL[abi] or arg(cpu, 1) != 0:
        return
    pid = arg(cpu, 0) & 0xffffffff
    try:
        if pid == 31337:
            panda.inject.skip(cpu, 0)
            direct["skipped"] += 1
        elif pid == 31338:
            panda.inject.set_args(cpu, {0: 1})
            direct["set"] += 1
    except InjectError as e:
        direct["err"].append(e)


@panda.queue_blocking
def drive():
    try:
        m.revert(panda, agent)
        _, applets = agent.run("busybox --list")
        applets = set(applets.decode(errors="replace").split())
        st0 = panda.inject.stats()

        # no_root_socks
        p = Policy(["socket", "socketcall"], no_root_socks, predicate=inet_socket)
        if "wget" in applets:
            _, out = agent.run("wget -q -O /dev/null http://127.0.0.1:9/ 2>&1; echo rc=$?")
        else:
            _, out = agent.run("nc 127.0.0.1 9 </dev/null 2>&1; echo rc=$?")
        p.stop()
        progress(f"no_root_socks: runs={p.runs} errors={p.errors} out={out!r}")
        C.check("no_root_socks: root's socket(AF_INET) fails with EACCES",
                b"ermission denied" in out and b"rc=0" not in out and not p.errors, repr(out))

        # untrusted_root
        agent.run("cp /bin/busybox /tmp/evil")
        p = Policy("execve", untrusted_root)
        _, out = agent.run("/tmp/evil echo evil-ran; echo rc=$?; /bin/busybox echo good-ran")
        p.stop()
        progress(f"untrusted_root: runs={p.runs} errors={p.errors} out={out!r}")
        C.check("untrusted_root: root's exec under /tmp is refused (EPERM: 126)",
                b"evil-ran" not in out and b"rc=126" in out and not p.errors, repr(out))
        C.check("untrusted_root: other programs run", b"good-ran" in out, repr(out))

        # file_access_log
        agent.put("/tmp/fal-marker.txt", b"marker contents\n", mode=0o644)
        log = []
        p = Policy(["openat", "open"], file_access_log(log))
        _, out = agent.run("cat /tmp/fal-marker.txt")
        p.stop()
        progress(f"file_access_log: runs={p.runs} errors={p.errors} log={log[:8]} out={out!r}")
        C.check("file_access_log: the open is logged, the file read",
                b"/tmp/fal-marker.txt" in log and out == b"marker contents\n" and not p.errors,
                f"{log[:8]} {out!r}")

        # sbom
        found = set()
        p = Policy("execve", sbom(found))
        _, out = agent.run("/bin/busybox echo sbom-a; /bin/busybox true && echo sbom-b")
        p.stop()
        progress(f"sbom: runs={p.runs} errors={p.errors} found={sorted(found)} out={out!r}")
        C.check("sbom: execs recorded, programs run", b"/bin/busybox" in found and
                b"sbom-a" in out and b"sbom-b" in out and not p.errors,
                f"{sorted(found)} {out!r}")

        # ctx.set_arg (a write of the buffer's last 5 bytes: busybox writes again after a short
        # write)
        def cut(ctx):
            ctx.set_arg(1, ctx.call.args[1] + 6)
            ctx.set_arg(2, 5)
            return
            yield
        c = panda.inject.coopt("write", cut, before_syscall=True, timeout=30,
                               predicate=lambda cpu, n: read_str(cpu, arg(cpu, 1), 10) ==
                               b"hello-hold")
        _, out = agent.run("echo hello-hold")
        _, err = wait_result(c, 10)
        progress(f"set_arg: out={out!r} err={err!r}")
        C.check("set_arg: write's buffer and count changed", out.startswith(b"hold\n") and err is None,
                f"{out!r} {err!r}")

        # finish with the task's own call
        agent.put("/tmp/yf.txt", b"finish with the read\n", mode=0o644)
        rets = []
        p = Policy("read", upper_read(rets))
        _, out = agent.run("dd if=/tmp/yf.txt bs=100 count=1 2>/dev/null")   # read(), no sendfile
        p.stop()
        progress(f"finish: out={out!r} rets={rets} runs={p.runs} errors={p.errors}")
        C.check("finish: the read made as an injected call, its data changed, its value kept",
                out == b"FINISH WITH THE READ\n" and 21 in rets and not p.errors,
                f"{out!r} {rets} {p.errors}")

        # panda.inject.skip / set_args from an entry callback
        rc1, _ = agent.run("kill -0 31337")
        rc2, _ = agent.run("kill -0 31338")
        progress(f"direct: kill 31337 rc={rc1}, kill 31338 rc={rc2}, {direct}")
        C.check("direct: panda.inject.skip(cpu, 0): kill(31337, 0) succeeds",
                rc1 == 0 and direct["skipped"] >= 1 and not direct["err"], f"{rc1} {direct}")
        C.check("direct: panda.inject.set_args: kill(31338, 0) made as kill(1, 0)",
                rc2 == 0 and direct["set"] >= 1, f"{rc2} {direct}")

        # signals during the hold, and a restart of the held call
        r0 = direct["resumed"]
        sp0 = panda.inject.stats()
        c = panda.inject.coopt(SLEEPS, held_sleep(1), predicate=sleeps(3), before_syscall=True,
                               timeout=60)
        agent.run("(sh -c 'echo $$ > /tmp/hs.pid; exec sleep 3'; echo exit=$? > /tmp/hs.out) "
                  "> /dev/null 2>&1 < /dev/null &")
        _, out = agent.run("sleep 0.5; p=$(cat /tmp/hs.pid); kill -STOP $p; sleep 0.3; "
                           "kill -CONT $p; sleep 1.5; kill -STOP $p; sleep 0.3; kill -CONT $p; "
                           "sleep 3; cat /tmp/hs.out")
        r, err = wait_result(c, 10)
        sp1 = panda.inject.stats()
        progress(f"signals: out={out!r} r={r} err={err!r} resumed entries "
                 f"{direct['resumed'] - r0} restarts {sp1['restarts'] - sp0['restarts']}")
        C.check("signals: the held sleep completes and exits 0",
                out.strip() == b"exit=0" and err is None and r == 0, f"{out!r} {r} {err!r}")
        # i386: the kernel restarts a SYSENTER call at the vDSO's INT 0x80, an entry that is
        # never held, so only the call itself is RESUMED
        C.check("signals: its own call (and its restart) delivered RESUMED",
                direct["resumed"] - r0 >= (1 if m.arch == "i386" else 2),
                str(direct["resumed"] - r0))

        # exit during the hold
        c = panda.inject.coopt(SLEEPS, held_sleep(20), predicate=sleeps(7), before_syscall=True,
                               timeout=4)
        agent.run("(sh -c 'echo $$ > /tmp/hx.pid; exec sleep 7') > /dev/null 2>&1 "
                  "< /dev/null &")
        agent.run("sleep 1; kill -9 $(cat /tmp/hx.pid)")
        r, err = wait_result(c, 30)
        progress(f"exit: r={r} err={err!r}")
        C.check("exit: the killed task's session ends", isinstance(err, InjectError), repr(err))

        t = time.monotonic()
        while time.monotonic() - t < 30:
            s = panda.inject.stats()
            if s["held"] == 0 and s["queued"] == 0:
                break
            agent.run("sleep 1")
        progress(f"engine stats {s}")
        C.check("nothing held or queued", s["held"] == 0 and s["queued"] == 0, str(s))
        C.check("holds counted", s["holds"] - st0["holds"] >= 8 and s["skipped"] > st0["skipped"],
                str(s))
        C.check("coopt's entry callback unsubscribed", not panda.inject._entry_on, "")
        _, out = agent.run("echo alive")
        C.check("the guest runs on", out.strip() == b"alive", repr(out))
    except Exception as e:
        import traceback
        C.check("ran to the end", False, repr(e))
        progress(traceback.format_exc()[-1500:])
    con = m.console_tail(n=1 << 20)
    bad = [ln for ln in con.splitlines() if BAD.search(ln)]
    C.check("guest console: no oops or segfault", not bad, " | ".join(bad[:3]))
    panda.end_analysis()


panda.run()
sys.exit(C.report(f"inject_hold {m.arch} smp{opt.smp}"))
