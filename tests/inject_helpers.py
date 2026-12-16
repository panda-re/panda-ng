"""panda.inject's helpers on a test machine: coopt, In/Out arguments, ctx.read_file/write_file,
and the two HyDE-based examples (python/examples/inject_ps.py, inject_pwreset.py).

Run: panda-python tests/inject_helpers.py <dir>/busybox-<arch>.json [--smp N]
(the machine is tests/testmachine.py's)

- inject_ps's hyper_ps, borrowed from the next task to make any call (coopt(None, ...)): it finds
  three `sleep 30`s, pid 1 with a command line, and the guest's own /proc listing (but for the
  pids that come and go between the two);
- inject_pwreset's pw_reset on a copy of a shadow file: the old hash comes back, the file has
  the new one and keeps its other lines;
- a `sleep 4` borrowed by name (the nanosleep family) and a predicate on its timespec: In and Out
  arguments (an Out larger than the scratch area, which grows), uname into an Out, read_file of
  a 10000-byte file, write_file of a new file, a failing read_file (InjectFailed, ENOENT); the
  sleep then exits 0;
- Decline: a generator that declines twice runs in a third task; the declined tasks are not
  borrowed again;
- afterwards nothing is held or queued, the guest runs on and its console shows no oops.
"""
import argparse
import os
import re
import sys
import time

from testlib import Checks, progress, skip_undeclared
from testmachine import Agent, Machine

PANDA_TEST = dict(area="inject", tier="guest", fixture="testmachine",
                  arches=["x86_64", "i386", "aarch64", "arm", "riscv32", "riscv64", "mipsel",
                          "mips", "mips64el", "mips64", "ppc", "ppc64", "ppc64le", "loongarch64"],
                  plugins=["syscalls2", "hypercaller"],
                  variants=dict(smp=dict(values=[1, 4],
                                         arches=["x86_64", "i386", "aarch64", "arm", "riscv32",
                                                 "riscv64", "mipsel", "mips", "ppc", "ppc64",
                                                 "ppc64le", "loongarch64"])),
                  xfail=[dict(when=dict(arch="riscv32"),
                              reason="the engine has no riscv32 system-call injector")],
                  timeout=600)

BAD = re.compile(r"(Oops|BUG:|Kernel panic|Unable to handle|general protection|segfault|"
                 r"Internal error|Call Trace)", re.I)

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
opt = ap.parse_args()
skip_undeclared(opt.image, PANDA_TEST)

m = Machine(opt.image, smp=opt.smp)
panda = m.panda()
C = Checks(m.arch)
agent = Agent(panda)
panda.load_plugin("syscalls2", {"load-info": False})

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "python",
                                "examples"))
from inject_ps import hyper_ps  # noqa: E402
from inject_pwreset import pw_reset, HASH  # noqa: E402
from pandare2.inject import syscall, In, Out, Decline, InjectFailed  # noqa: E402

SLEEPS = ["nanosleep", "clock_nanosleep", "clock_nanosleep_time64", "clock_nanosleep_time32"]
BIG = bytes((i * 7 + i // 251) & 0xff for i in range(10000))


def sleeps(secs):
    """A predicate: the call's timespec (nanosleep's first argument, clock_nanosleep's third)
    asks for @secs seconds"""
    def pred(cpu, callno):
        for i in (1, 3):
            try:
                b = bytes(panda.virtual_memory_read(
                    cpu, panda.arch.get_arg(cpu, i, convention="syscall"), 8))
            except ValueError:
                continue
            if secs in (int.from_bytes(b[:4], "little"), int.from_bytes(b[:4], "big"),
                        int.from_bytes(b[4:], "big")):
                return True
        return False
    return pred


def buffers(ctx):
    out = {}
    out["pid"] = yield syscall("getpid")
    name = "newuname" if ctx.number("newuname") else "uname"
    yield syscall(name, u := Out(390))              # struct new_utsname: 6 x 65
    out["sysname"] = u.data[:65].split(b"\0")[0]
    fd = yield syscall("openat", -100, In("/tmp/big.bin"), 0, check=True)
    n = yield syscall("read", fd, big := Out(40000), 40000)      # more than the scratch area
    out["read"] = big.data[:n] if n > 0 else n
    yield syscall("close", fd)
    out["read_file"] = yield from ctx.read_file("/tmp/big.bin")
    out["wrote"] = yield from ctx.write_file("/tmp/helpers.out", b"written by write_file\n")
    try:
        yield from ctx.read_file("/nonexistent/helpers")
        out["enoent"] = "read"
    except InjectFailed as e:
        out["enoent"] = e.errno
    return out


def declines(seen):
    def gen(ctx):
        pid = yield syscall("getpid")
        seen.append(pid)
        if len(seen) <= 2:
            raise Decline()
        return pid
    return gen


@panda.queue_blocking
def drive():
    try:
        m.revert(panda, agent)
        agent.run("for i in 1 2 3; do (exec sleep 30 &) ; done; sleep 1")
        # HyperPS
        t0 = time.time()
        c = panda.inject.coopt(None, hyper_ps)       # 5 s: a task blocked longer is let go
        agent.run("true")
        try:
            procs, err = c.result(60), None
        except Exception as e:
            procs, err = None, e
        progress(f"hyper_ps: {time.time() - t0:.2f}s tries={c.tries} err={err!r} "
                 f"n={len(procs or {})}")
        C.check("hyper_ps: completed", err is None and procs, repr(err))
        for pid, (cmd, comm) in sorted((procs or {}).items()):
            progress(f"  {pid:5d} {comm:16} {cmd}")
        if procs:
            _, out = agent.run("ls /proc | grep -E '^[0-9]+$' | tr '\\n' ' '")
            theirs = {int(x) for x in out.split() if int(x) <= max(procs)}
            ours = set(procs)
            n_sleep = sum(1 for cmd, comm in procs.values() if comm == "sleep")
            C.check("hyper_ps: finds the three sleep 30s", n_sleep >= 3, str(n_sleep))
            C.check("hyper_ps: pid 1 with a command line", 1 in procs and procs[1][0],
                    repr(procs.get(1)))
            C.check("hyper_ps: matches the guest's /proc (but transient pids)",
                    len(ours ^ theirs) <= 4, f"ours only {ours - theirs} theirs only "
                                              f"{theirs - ours}")
        # PwReset
        agent.run("printf 'root:$1$oldhash$xyz:19000:0:99999:7:::\\n"
                  "daemon:*:19000:0:99999:7:::\\n' > /tmp/shadow")
        c = panda.inject.coopt(None, pw_reset("/tmp/shadow", HASH))
        agent.run("true")
        try:
            old, err = c.result(60), None
        except Exception as e:
            old, err = None, e
        _, out = agent.run("cat /tmp/shadow")
        progress(f"pw_reset: old={old!r} err={err!r} file={out!r}")
        C.check("pw_reset: the old hash comes back", err is None and old == "$1$oldhash$xyz",
                f"{old!r} {err!r}")
        C.check("pw_reset: the file has the new hash and keeps its other lines",
                out.startswith(b"root:" + HASH.encode() + b":19000") and b"daemon:*" in out,
                repr(out))
        # In/Out and the file helpers, in a sleep borrowed by name
        agent.put("/tmp/big.bin", BIG, mode=0o644)
        _, sz = agent.run("wc -c < /tmp/big.bin")
        c = panda.inject.coopt(SLEEPS, buffers, predicate=sleeps(4), timeout=30)
        agent.run("(sh -c 'echo $$ > /tmp/s4.pid; exec sleep 4' > /tmp/s4.out 2>&1 < /dev/null; "
                  "echo exit=$? >> /tmp/s4.out) &")
        try:
            r, err = c.result(60), None
        except Exception as e:
            r, err = None, e
        _, out = agent.run("sleep 1; cat /tmp/s4.pid; echo ==; cat /tmp/s4.out; echo ==; "
                           "cat /tmp/helpers.out")
        pidtxt, sout, hout = (out.split(b"==\n") + [b"", b""])[:3]
        short = {k: len(v) if isinstance(v, bytes) and len(v) > 40 else v
                 for k, v in (r or {}).items()}
        progress(f"buffers: big.bin {sz.strip()!r} bytes; err={err!r} {short}")
        C.check("buffers: completed in the sleep (by name and predicate)",
                err is None and r and str(r["pid"]).encode() == pidtxt.strip(),
                f"{err!r} {r and r['pid']} {pidtxt!r}")
        if r:
            C.check("buffers: uname into an Out", r["sysname"] == b"Linux", repr(r["sysname"]))
            C.check("buffers: In path, a 40000-byte Out (the scratch area grows)",
                    r["read"] == BIG, repr(r["read"])[:80])
            C.check("buffers: read_file of 10000 bytes", r["read_file"] == BIG,
                    repr(r["read_file"])[:80])
            C.check("buffers: write_file", r["wrote"] == 22 and hout == b"written by "
                    b"write_file\n", f"{r['wrote']} {hout!r}")
            C.check("buffers: a failing read_file raises InjectFailed (ENOENT)",
                    r["enoent"] == 2, repr(r["enoent"]))
        C.check("buffers: the sleep exits 0", b"exit=0" in sout, repr(sout))
        # Decline
        seen = []
        c = panda.inject.coopt(None, declines(seen), timeout=30)
        agent.run("for i in 1 2 3 4; do (sleep 1 &) ; done; sleep 2")
        try:
            pid, err = c.result(60), None
        except Exception as e:
            pid, err = None, e
        progress(f"decline: seen {seen} tries={c.tries} declined={c.declined} -> {pid} {err!r}")
        C.check("decline: two tasks declined, the third ran it",
                err is None and c.tries == 3 and len(c.declined) == 2 and pid == seen[2] and
                c.target_key not in c.declined, f"{seen} {c.tries} {c.declined} {err!r}")
        t = time.monotonic()
        while time.monotonic() - t < 20:
            s = panda.inject.stats()
            if s["held"] == 0 and s["queued"] == 0:
                break
            time.sleep(0.1)
        progress(f"engine stats {s}")
        C.check("nothing held or queued", s["held"] == 0 and s["queued"] == 0, str(s))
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
sys.exit(C.report(f"inject_helpers {m.arch} smp{opt.smp}"))
