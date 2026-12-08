#!/usr/bin/env python3
"""Round-robin SMP: block callbacks get the vCPU that runs the block, and don't move another vCPU.

Run: panda-python tests/smp_cpu_index_mips.py [--arch mipsel|mips] [--smp 2] [--cb start|end|insn]
     [--accel tcg,thread=single] [--seconds 4]

No kernel or disk: malta (24Kf), -smp N, a bare-metal program as -bios (every vCPU starts at the
reset vector; source tests/programs/smp_cpuidx_mips.S, bytes below). Each vCPU loops calling a
shared leaf S with t0 = 1; S clears t0 before it returns, so S sees t0 == 0 only if the vCPU's pc
was moved there from outside. Per-vCPU counters at phys 16*ticket: +0 iterations, +4 entries of S
without a call, +8 0x100|ticket once started.

Under round-robin TCG (thread=single, or any target or option without MTTCG) the vCPUs share
translated blocks. QEMU's plugin code generation used to put the translating vCPU's index into the
block as a constant when the vCPU had no CF_PARALLEL, which round-robin vCPUs never have, so a
block translated by vCPU A and run by vCPU B called its callbacks with A. Every PANDA callback got
the wrong CPUState, and on targets whose block start syncs the pc from the block (mips, ppc), A's
pc was set to B's block: A later resumed there with its own registers.

Checks: every vCPU ran its loop; no vCPU entered S without a call; every block callback's cpu is
the running vCPU (get_cpu(), current_cpu); the callbacks name every vCPU.
"""
import argparse
import collections
import os
import struct
import sys
import tempfile
import threading

from testlib import Checks

PANDA_TEST = dict(area="engine", tier="guest", fixture="none", arches=["mipsel", "mips"],
                  args=["--arch", "{arch}"], variants=dict(smp=dict(values=[2, 4], default=2,
                                         arches=["mipsel", "mips"])),
                  timeout=300)

# tests/programs/smp_cpuidx_mips.S: llvm-mc -triple=mipsel-unknown-linux -mcpu=mips32r2
# -filetype=obj; objcopy -O binary -j .text
FW_EL = bytes.fromhex(
    "00a0103c00011ac201004c2700010ce2fcff80110000000000d91a0021881b02"
    "000020ae040020ae00014b2708002bae00000824010008240600110400000000"
    "0000298e01002925000029aef9ff001000000000040000150000000004002a8e"
    "01004a2504002aae000008240800e00300000000")

ap = argparse.ArgumentParser()
ap.add_argument("--arch", default="mipsel", choices=["mipsel", "mips"])
ap.add_argument("--smp", type=int, default=2)
ap.add_argument("--cb", default="start", choices=["start", "end", "insn"])
ap.add_argument("--accel", default="tcg,thread=single")
ap.add_argument("--seconds", type=float, default=4)
opt = ap.parse_args()

from pandare2 import Panda  # noqa: E402

# malta swaps each 32-bit word of a little-endian -bios image, so both endians get the same bytes.
fw = b"".join(FW_EL[i:i + 4][::-1] for i in range(0, len(FW_EL), 4))
tmp = tempfile.mkdtemp(prefix="smp-cpuidx-")
fwp = os.path.join(tmp, "fw.bin")
with open(fwp, "wb") as f:
    f.write(fw)
panda = Panda(arch=opt.arch, mem="64M", extra_args=[
    "-M", "malta", "-cpu", "24Kf", "-smp", str(opt.smp), "-bios", fwp, "-accel", opt.accel,
    "-display", "none", "-monitor", "none", "-serial", "none", "-nic", "none"])

lock = threading.Lock()
named = collections.Counter()       # the callback's cpu_index -> calls
running = collections.Counter()     # the running vCPU's cpu_index -> calls
wrong = [0]


def seen(cpu):
    run = panda.get_cpu()
    with lock:
        named[cpu.cpu_index] += 1
        running[run.cpu_index] += 1
        if cpu != run:
            wrong[0] += 1


if opt.cb == "start":
    @panda.cb_start_block_exec
    def _start(cpu, tb):
        seen(cpu)
elif opt.cb == "end":
    @panda.cb_end_block_exec
    def _end(cpu, tb):
        seen(cpu)
else:
    @panda.cb_insn_translate
    def _itrans(cpu, pc):
        return True

    @panda.cb_insn_exec
    def _insn(cpu, pc):
        seen(cpu)
        return 0

res = {}


def collect():
    raw = panda.physical_memory_read(0, 16 * opt.smp)
    fmt = "<4I" if opt.arch == "mipsel" else ">4I"
    res["slots"] = [struct.unpack_from(fmt, raw, 16 * i)[:3] for i in range(opt.smp)]
    panda.end_analysis()


threading.Timer(opt.seconds, lambda: panda.queue_main_loop_wait_fn(collect)).start()
panda.run()
os.unlink(fwp)
os.rmdir(tmp)

C = Checks(opt.arch)
slots = res.get("slots") or []
print(f"config: {opt.arch} smp={opt.smp} cb={opt.cb} accel={opt.accel}; slots (iterations, "
      f"entries without a call, tag) {slots}; callbacks by named cpu {dict(named)}, by running "
      f"cpu {dict(running)}, wrong {wrong[0]}")
C.check("every vCPU started and ran its loop",
        len(slots) == opt.smp and all(tag == 0x100 | i and it > 1000 for i, (it, _, tag) in enumerate(slots)),
        slots)
C.check("no vCPU was moved into another vCPU's code", all(s[1] == 0 for s in slots), slots)
C.check("every block callback got the running vCPU", wrong[0] == 0 and sum(named.values()) > 0,
        (wrong[0], dict(named), dict(running)))
C.check("the callbacks name every vCPU", set(named) == set(range(opt.smp)), dict(named))
sys.exit(C.report(f"smp_cpu_index_mips {opt.arch} smp{opt.smp} {opt.cb} {opt.accel}"))
