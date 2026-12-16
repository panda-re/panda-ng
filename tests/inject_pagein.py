"""panda.inject's page-in on a test machine: ctx.read/ctx.write on pages the task doesn't have
present, paged in by a call in the task (madvise(MADV_POPULATE_*), or on kernels before 5.14 and
with ``panda.inject.page_in = "fallback"``, faccessat for a read and a futex add of 0 for a
write).

Run: panda-python tests/inject_pagein.py <dir>/busybox-<arch>.json [--smp N]
(the machine is tests/testmachine.py's; the guest program is tests/programs/pagein.c)

Three phases, each on its own set of the program's regions (pagein.c's comment has them):
  0  a session holding the program at its nanosleep (coopt(before_syscall=True)), page-in "auto",
     and ctx.read_file there too;
  1  an ordinary session (task= or asid=) at the program's next boundary, "auto";
  2  the same with page_in = "fallback".
On LoongArch (no syscalls2 there: no holds, no task key) phase 0 is an ordinary session too, on
the program's ASID, found from a marker the program writes (and found again when a session times
out: the kernel moves an address space to a new ASID).
Pages are the guest kernel's (the program says): 4 KiB, 16 KiB or 64 KiB; with pages bigger than
4 KiB the session finds the size (``ctx.page_size``) at the write across a page boundary.
In each: an untouched anonymous page reads as zero; a write to the next one, one across a page
boundary, one to a private writable file mapping (not the file) and one to a page shared
copy-on-write with a forked child (the child's copy keeps its bytes) land, and the program sees
them; an untouched private read-only file page reads as the file, and a write to it fails with
EFAULT before and after that read (nothing changes); an unmapped page fails both ways with EFAULT
and the program lives on. "auto" pages in by madvise from 5.14 on and by the older calls before;
"fallback" never calls madvise. Afterwards nothing is held or queued, and the console shows no
oops.
"""
import argparse
import base64
import gzip
import re
import struct
import sys
import threading
import time

from testlib import Checks, progress
from testmachine import Agent, Machine

PANDA_TEST = dict(area="inject", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "riscv64", "arm", "i386", "mipsel", "mips",
                          "mips64el", "mips64", "ppc", "ppc64", "loongarch64"],
                  plugins=["syscalls2", "hypercaller"],
                  variants=dict(smp=[1, 4]), timeout=600)

BAD = re.compile(r"(Oops|BUG:|Kernel panic|Unable to handle|general protection|segfault|"
                 r"Internal error|Call Trace)", re.I)

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
opt = ap.parse_args()

m = Machine(opt.image, smp=opt.smp)
panda = m.panda()
C = Checks(m.arch)
agent = Agent(panda)
SC2 = m.arch != "loongarch64"       # syscalls2 has no loongarch64 profile
if SC2:
    panda.load_plugin("syscalls2", {"load-info": False})

from programs.pagein_programs import PROGRAMS  # noqa: E402
from pandare2.inject import syscall, InjectFailed, InjectTimeout  # noqa: E402

PG = 4096           # the guest's page size: the program says (pagein.c)
NPHASE = 3
SLEEPS = ["nanosleep", "clock_nanosleep", "clock_nanosleep_time64", "clock_nanosleep_time32"]
NAP = 123456789
REGIONS = ["fresh", "span", "filer", "filew", "ro", "cow", "hole"]
FILE = bytes((i * 13 + i // 4096) & 0xff for i in range(3 * 65536))
prog = "ppc64le" if m.arch == "ppc64" and "64le" in str(m.image.get("extra_args")) else m.arch


def data(r, p):
    i = REGIONS.index(r)
    return bytes([0x50, 0x47, i, p, 0xa5, 0x5a, i ^ p, 0x77])


def napping(cpu, callno):
    """The program's nanosleep: a timespec of 0 s and NAP ns (32- or 64-bit fields, either byte
    order) at one of the first 4 arguments"""
    for i in range(4):
        try:
            b = bytes(panda.virtual_memory_read(
                cpu, panda.arch.get_arg(cpu, i, convention="syscall"), 16))
        except (ValueError, Exception):
            continue
        for off in (4, 8, 12):
            if NAP in (int.from_bytes(b[off:off + 4], "little"),
                       int.from_bytes(b[off:off + 4], "big")):
                return True
    return False


found = dict(marker=None, want=None, asid=None, ev=threading.Event())


@panda.cb_start_block_exec(name="pagein_find", enabled=False)
def find_program(cpu, tb):
    """Without syscalls2: the program's ASID, where its marker reads as the parent's"""
    if panda.in_kernel_mode(cpu) or found["ev"].is_set():
        return
    try:
        b = bytes(panda.virtual_memory_read(cpu, found["marker"], 16))
    except Exception:
        return
    if b == found["want"]:
        found["asid"] = panda.current_asid(cpu)
        found["ev"].set()


def program_asid():
    found["ev"].clear()
    panda.enable_callback("pagein_find")
    ok = found["ev"].wait(60)
    panda.disable_callback("pagein_find")
    return dict(asid=found["asid"]) if ok else None


def run_session(gen, target):
    """An ordinary session; without syscalls2, again on the program's ASID while one times out"""
    for _ in range(1 if SC2 else 5):
        s = panda.inject(gen, timeout=30 if SC2 else 5, **(target or program_asid() or {}))
        try:
            return s, s.result(120), None
        except InjectTimeout as e:
            err = e
            if SC2:
                break
        except Exception as e:
            return s, None, e
    return s, None, err


def errno_of(g):
    try:
        yield from g
        return "ok"
    except InjectFailed as e:
        return e.errno


def phase(p, A, read_file=False):
    def gen(ctx):
        a = {r: A[(p, r)] for r in REGIONS}
        out = {"pid": (yield syscall("getpid"))}
        out["fresh"] = yield from ctx.read(a["fresh"], PG)
        yield from ctx.write(a["fresh"] + PG + 0x10, data("fresh", p))
        yield from ctx.write(a["span"] + PG - 4, data("span", p))
        out["filer"] = yield from ctx.read(a["filer"], PG)
        yield from ctx.write(a["filew"] + 0x20, data("filew", p))
        out["ro_w1"] = yield from errno_of(ctx.write(a["ro"] + 0x40, b"nope"))
        out["ro"] = yield from ctx.read(a["ro"] + 0x40, 64)
        out["ro_w2"] = yield from errno_of(ctx.write(a["ro"] + 0x40, b"nope"))
        yield from ctx.write(a["cow"] + 0x30, data("cow", p))
        out["hole_r"] = yield from errno_of(ctx.read(a["hole"], 4))
        out["hole_w"] = yield from errno_of(ctx.write(a["hole"], b"x"))
        if read_file:
            out["read_file"] = yield from ctx.read_file("/tmp/pagein.dat", limit=100)
        out["page_size"] = ctx.page_size
        return out
    return gen


def kernel_version():
    _, out = agent.run("uname -r")
    v = re.match(rb"(\d+)\.(\d+)", out.strip())
    return (int(v[1]), int(v[2])) if v else (0, 0)


def check_phase(p, r, err, sess, mode, populate):
    tag = f"phase {p} ({'hold' if p == 0 and SC2 else 'session'}, {mode})"
    C.check(f"{tag}: completed", err is None and r, repr(err))
    if not r:
        return
    C.check(f"{tag}: an untouched anonymous page reads as zero", r["fresh"] == bytes(PG),
            repr(r["fresh"][:16]))
    C.check(f"{tag}: an untouched private file page reads as the file", r["filer"] == FILE[:PG],
            repr(r["filer"][:16]))
    C.check(f"{tag}: a read-only page: writes fail (EFAULT) before and after a read, the read "
            f"works", r["ro_w1"] == 14 and r["ro_w2"] == 14 and
            r["ro"] == FILE[2 * PG + 0x40:2 * PG + 0x80], f"{r['ro_w1']} {r['ro_w2']}")
    C.check(f"{tag}: an unmapped page: EFAULT both ways", r["hole_r"] == 14 and r["hole_w"] == 14,
            f"{r['hole_r']} {r['hole_w']}")
    if "read_file" in r:
        C.check(f"{tag}: ctx.read_file in a held session", r["read_file"] == FILE[:100],
                repr(r["read_file"][:16]))
    hows = {h for _, _, h, _ in sess.page_ins}
    progress(f"{tag}: page-ins {len(sess.page_ins)} by {sorted(hows)}, page size "
             f"{r['page_size']} (the program's {PG})")
    C.check(f"{tag}: the pages paged in are aligned to the page size the session used",
            all(a % r["page_size"] == 0 for a, _, _, _ in sess.page_ins), str(sess.page_ins))
    if PG != 4096:
        # phase 0's write across a page boundary starts in an unaligned 4 KiB piece: madvise
        # refuses it, and the page size is found (and kept for the later phases)
        C.check(f"{tag}: the session knows the page size ({PG})", r["page_size"] == PG,
                str(r["page_size"]))
    if mode == "fallback" or not populate:
        C.check(f"{tag}: paged in by the older calls (no madvise)",
                hows and not hows & {"madvise"} and hows <= {"faccessat", "futex"}, str(hows))
    else:
        C.check(f"{tag}: paged in by madvise(MADV_POPULATE_*)", hows == {"madvise"}, str(hows))


@panda.queue_blocking
def drive():
    global PG
    try:
        m.revert(panda, agent)
        kv = kernel_version()
        populate = kv >= (5, 14)
        progress(f"kernel {kv}: MADV_POPULATE_* expected {populate}")
        agent.put("/tmp/pagein.dat", FILE, mode=0o644)
        agent.put("/tmp/pagein", gzip.decompress(base64.b64decode(PROGRAMS[prog])))
        agent.run("rm -f /tmp/pagein.go; (/tmp/pagein /tmp/pagein.dat %d > /tmp/pagein.out 2>&1; "
                  "echo exit=$? >> /tmp/pagein.out) < /dev/null > /dev/null 2>&1 &" % NPHASE)
        out = b""
        for _ in range(100):
            _, out = agent.run("cat /tmp/pagein.out")
            if b"ready" in out or b"exit=" in out:
                break
            time.sleep(0.2)
        A = {}
        for ln in out.decode(errors="replace").splitlines():
            f = ln.split()
            if len(f) == 2 and f[0] == "pagesize":
                PG = int(f[1])
            if len(f) == 2 and f[0] == "marker":
                found["marker"] = int(f[1], 16)
            if len(f) == 4 and f[0] == "addr":
                A[(int(f[1]), f[2])] = int(f[3], 16)
        C.check("program ready", b"ready" in out and len(A) == NPHASE * len(REGIONS), repr(out))
        if b"ready" not in out:
            return
        if SC2:
            # 0: held at its nanosleep
            c = panda.inject.coopt(SLEEPS, phase(0, A, read_file=True), predicate=napping,
                                   timeout=30, before_syscall=True)
            try:
                r, err = c.result(120), None
            except Exception as e:
                r, err = None, e
            s0 = c.session
            held = c.session is not None and c.session.held
            target = c.target
        else:
            pid = int(re.search(rb"ready (\d+)", out)[1])
            found["want"] = b"PAGEINPA" + struct.pack("<Q", pid)       # loongarch64
            s0, r, err = run_session(phase(0, A, read_file=True), None)
            held, target = True, None
        check_phase(0, r, err, s0, "auto", populate)
        C.check("phase 0: ran in the program" + (", held" if SC2 else ""), r and held and
                b"ready %d" % r["pid"] in out, f"{r and r['pid']}")
        progress(f"target {target}")
        # 1, 2: ordinary sessions at its next boundary
        for p, mode in ((1, "auto"), (2, "fallback")):
            panda.inject.page_in = mode
            s, r, err = run_session(phase(p, A), target)
            panda.inject.page_in = "auto"
            check_phase(p, r, err, s, mode, populate)
        agent.run("touch /tmp/pagein.go")
        for _ in range(100):
            _, out = agent.run("cat /tmp/pagein.out")
            if b"exit=" in out:
                break
            time.sleep(0.2)
        progress(out.decode(errors="replace")[out.find(b"check"):])
        checks = re.findall(rb"check (\S+) (\S+) (ok|bad)", out)
        for p, name, res in checks:
            if res != b"ok":
                C.check(f"program: {name.decode()} of phase {p.decode()}", False, "bad")
        C.check("program: every region holds what the test wrote, and nothing else changed "
                "(the file, the read-only pages, the child's copy-on-write copies)",
                len(checks) == NPHASE * 8 + 1 and all(x[2] == b"ok" for x in checks),
                f"{len(checks)} checks")
        C.check("program: the child exits 0, the program exits 0 (no fault)",
                b"childstatus 0" in out and b"exit=0" in out, repr(out[-80:]))
        t = time.monotonic()
        while time.monotonic() - t < 20:
            st = panda.inject.stats()
            if st["held"] == 0 and st["queued"] == 0:
                break
            time.sleep(0.1)
        C.check("nothing held or queued", st["held"] == 0 and st["queued"] == 0, str(st))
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
sys.exit(C.report(f"inject_pagein {m.arch} smp{opt.smp}"))
