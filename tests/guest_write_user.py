"""panda_guest_write_virt_user on a test machine: a write only where the task's own store could.

Run: panda-python tests/guest_write_user.py <dir>/busybox-<arch>.json [--smp N]
(the machine is tests/testmachine.py's)

tests/programs/write_user.c maps one page of each kind and hypercalls READY with their addresses.
From that hypercall (the program's thread, its address space), the test writes each one through
panda.guest.write_virt_user. Checks:
- a present, writable anonymous page is written (all of it);
- refused with GuestWriteFault, and nothing written: a read-only private file mapping (the file's
  page cache), the shared zero page, a copy-on-write page shared with a forked child, a write that
  starts on a writable page and runs into the zero page, an unmapped page;
- refused with GuestWriteInvalid: an empty write;
- the program then finds 0x5a bytes in the writable page and nothing else changed (the file, the
  zero page, its and the child's copy of the shared page, either half of the spanning write), and
  exits 0; the guest console shows no oops or BUG.
"""
import argparse
import base64
import gzip
import re
import struct
import sys
import threading

from testlib import Checks, progress
from testmachine import Agent, Machine

PANDA_TEST = dict(area="mem", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "riscv64"], plugins=["hypercaller"],
                  variants=dict(smp=[1, 4]), timeout=600)

MAGIC = 0x46525431
BAD = re.compile(r"(Oops|BUG:|Kernel panic|Unable to handle|general protection|segfault)", re.I)
REGIONS = ["RW", "RO", "ZERO", "COW", "SPAN", "HOLE"]

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
opt = ap.parse_args()

m = Machine(opt.image, smp=opt.smp)
panda = m.panda()
arch = m.arch
C = Checks(arch)
agent = Agent(panda)

from programs.write_user_programs import PROGRAMS  # noqa: E402
from pandare2.guest import GuestWriteFault, GuestWriteInvalid  # noqa: E402

st = dict(ready=threading.Event(), done=threading.Event(), results={}, done_args=None)


def attempt(cpu, addr, data):
    try:
        panda.guest.write_virt_user(cpu, addr, data)
        return "ok"
    except GuestWriteFault:
        return "fault"
    except GuestWriteInvalid:
        return "invalid"
    except Exception as e:             # anything else is a failure the checks report
        return repr(e)


def writes(cpu, table, pg):
    addrs = struct.unpack("<6Q", bytes(panda.virtual_memory_read(cpu, table, 48)))
    r = st["results"]
    r["RW"] = attempt(cpu, addrs[0], b"\x5a" * pg)
    for name, addr in zip(REGIONS[1:], addrs[1:]):
        r[name] = attempt(cpu, addr, b"\xee" * 16)
    r["empty"] = attempt(cpu, addrs[0], b"")


@panda.hypercall(MAGIC, mutates=True)
def hc(cpu):
    op, a, b = (panda.arch.get_arg(cpu, i, convention="syscall") for i in range(2, 5))
    if op == 1:                                          # READY(table, page size)
        try:
            writes(cpu, a, b)
        finally:
            st["ready"].set()
    elif op == 2:                                        # DONE(bad regions, child status)
        st["done_args"] = (a, b)
        st["done"].set()
    panda.guest.set_retval(cpu, 0)


@panda.queue_blocking
def drive():
    try:
        m.revert(panda, agent)
        agent.put("/tmp/wu", gzip.decompress(base64.b64decode(PROGRAMS[arch])))
        _, out = agent.run("/tmp/wu /tmp/wu.f > /tmp/wu.out 2>&1; echo exit=$? >> /tmp/wu.out; "
                           "cat /tmp/wu.out", timeout=120)
        progress(f"guest_write_user: {out.decode(errors='replace').strip()}")
        r = st["results"]
        C.check("READY hypercall", st["ready"].is_set())
        C.check("a writable, present page: written", r.get("RW") == "ok", str(r.get("RW")))
        for name, what in (("RO", "a read-only file mapping"), ("ZERO", "the shared zero page"),
                           ("COW", "a copy-on-write page shared with a child"),
                           ("SPAN", "a write from a writable page into the zero page"),
                           ("HOLE", "an unmapped page")):
            C.check(f"{what}: refused (GuestWriteFault)", r.get(name) == "fault", str(r.get(name)))
        C.check("an empty write: GuestWriteInvalid", r.get("empty") == "invalid", str(r.get("empty")))
        da = st["done_args"]
        C.check("DONE hypercall", da is not None)
        if da:
            bad = da[0] & 0xffffffff
            C.check("the program sees the RW write and nothing else changed", bad == 0,
                    ", ".join(n for i, n in enumerate(REGIONS) if bad >> i & 1) or "")
            C.check("the child's copy-on-write copy is intact", da[1] & 0xffff == 0, hex(da[1]))
        C.check("program exits 0", b"exit=0" in out, out.decode(errors="replace")[-300:])
    except Exception as e:
        import traceback
        C.check("the checks ran to the end", False, repr(e))
        progress("guest_write_user: " + traceback.format_exc().replace("\n", " | ")[-800:])
    con = m.console_tail(n=1 << 20)
    hits = [ln for ln in con.splitlines() if BAD.search(ln)]
    C.check("guest console: no oops or BUG", not hits, " | ".join(hits[:3]))
    panda.end_analysis()


panda.run()
sys.exit(C.report(f"guest_write_user {arch} smp{opt.smp}"))
