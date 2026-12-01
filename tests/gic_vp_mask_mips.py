#!/usr/bin/env python3
"""The MIPS GIC raises a pending local compare interrupt when it is unmasked.

Run: panda-python tests/gic_vp_mask_mips.py [--arch mipsel|mips] [--seconds 20]

No kernel or disk: the configurable machine with one MIPS32 CPU, 16 MiB of RAM at 0 and a
mips-gic (one VP) at 0x1fbc0000, running a bare-metal program (source
tests/programs/gicmask_mips.S, built by build_gicmask.sh into gicmask_programs.py) that polls
CP0 Cause with interrupts off and leaves its results in RAM.

The GIC's local compare interrupt reaches the CPU pin as VP_PEND & VP_MASK, a level. QEMU's
hw/intc/mips_gic.c used to recompute the pin only when the compare fired or was written, so a
compare that expired while masked was not delivered when VP_SMASK unmasked it, but a whole
32-bit counter wrap later (about 43 s at the GIC's 100 MHz). An SMP Linux guest hits this on
every CPU it brings up (the GIC driver RMASKs all local interrupts, the clockevent programs the
compare, and only then is the compare SMASKed): no timer tick on that CPU for the wrap, and soft
lockups. VP_RMASK likewise left a pending compare driving the pin, and VP_COMPARE_MAP left it on
its old pin.

Checks: an unmasked compare raises IP2 when it expires (the control); VP_RMASK of the pending
compare lowers IP2; a masked compare that expires sets VP_PEND and leaves IP2 low; VP_SMASK then
raises IP2 at once; VP_COMPARE_MAP moves the level from IP2 to IP3; VP_RMASK on pin 0 again leaves
both low.
"""
import argparse
import base64
import os
import struct
import sys
import tempfile
import threading
import time

from testlib import Checks

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "programs"))
from gicmask_programs import PROGRAMS  # noqa: E402

PANDA_TEST = dict(area="engine", tier="guest", fixture="none", arches=["mipsel", "mips"],
                  args=["--arch", "{arch}"], timeout=120)

IP2, IP3 = 1 << 10, 1 << 11
FIELDS = ["state", "control", "control_rmask", "pend_masked", "cause_pre", "cause_smask",
          "mask_smask", "cause_remap", "cause_rmask"]

ap = argparse.ArgumentParser()
ap.add_argument("--arch", default="mipsel", choices=["mipsel", "mips"])
ap.add_argument("--cpu", default="34Kf")
ap.add_argument("--accel", default="tcg,thread=single")
ap.add_argument("--seconds", type=float, default=20, help="give up after this long")
opt = ap.parse_args()

from pandare2 import Panda, MachineBuilder  # noqa: E402

tmp = tempfile.mkdtemp(prefix="gicmask-")
elf = os.path.join(tmp, f"gicmask_{opt.arch}.elf")
with open(elf, "wb") as f:
    f.write(base64.b64decode(PROGRAMS[opt.arch]))
m = (MachineBuilder(opt.arch)
     .cpu(opt.cpu)
     .ram(0, "16M")
     .device("mips-gic", mmio=[0x1fbc0000], id="gic", **{"num-vp": 1, "num-irq": 64})
     .kernel(elf))
panda = Panda(arch=opt.arch, machine=m, extra_args=[
    "-accel", opt.accel, "-display", "none", "-monitor", "none", "-serial", "none", "-nic", "none"])

fmt = (">" if opt.arch == "mips" else "<") + f"{len(FIELDS)}I"
res = {}
t0 = time.time()


def poll():
    v = dict(zip(FIELDS, struct.unpack(fmt, panda.physical_memory_read(0x800, 4 * len(FIELDS)))))
    if v["state"] == 0x600d or time.time() - t0 >= opt.seconds:
        res.update(v)
        panda.end_analysis()
    else:
        threading.Timer(0.5, lambda: panda.queue_main_loop_wait_fn(poll)).start()


threading.Timer(0.5, lambda: panda.queue_main_loop_wait_fn(poll)).start()
panda.run()
os.unlink(elf)
os.rmdir(tmp)

print("results:", {k: hex(v) for k, v in res.items()})
C = Checks(opt.arch)
C.check("the program ran to the end", res.get("state") == 0x600d, res.get("state"))
if res.get("state") == 0x600d:
    C.check("control: an unmasked compare raises IP2 when it expires", res["control"] & IP2,
            hex(res["control"]))
    C.check("VP_RMASK of a pending compare lowers IP2", not res["control_rmask"] & IP2,
            hex(res["control_rmask"]))
    C.check("a compare that expires while masked sets VP_PEND and leaves IP2 low",
            res["pend_masked"] & 2 and not res["cause_pre"] & IP2,
            (hex(res["pend_masked"]), hex(res["cause_pre"])))
    C.check("VP_SMASK of the pending compare raises IP2 at once",
            res["mask_smask"] & 2 and res["cause_smask"] & IP2,
            (hex(res["mask_smask"]), hex(res["cause_smask"])))
    C.check("VP_COMPARE_MAP moves the pending compare from IP2 to IP3",
            res["cause_remap"] & (IP2 | IP3) == IP3, hex(res["cause_remap"]))
    C.check("VP_RMASK on pin 0 again leaves IP2 and IP3 low",
            not res["cause_rmask"] & (IP2 | IP3), hex(res["cause_rmask"]))
sys.exit(C.report(f"gic_vp_mask_mips {opt.arch} {opt.cpu} {opt.accel}"))
