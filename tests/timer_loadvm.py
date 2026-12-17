"""An aarch64 snapshot taken while the virtual timer's interrupt is pending but not taken wakes WFI
after loadvm.

Run: panda-python tests/timer_loadvm.py

tests/programs/timerwfi_aarch64.S (bare metal on virt, GICv2, every interrupt masked) routes the
virtual timer's PPI through the GIC and sets the timer to have fired already: the CPU's IRQ line
stays high, is never taken, and each WFI in the program's loop wakes at once; the loop counts its
passes. The test saves a snapshot there (CNTV_CTL = ENABLE | ISTATUS, the line high: the state a
guest is in when a snapshot lands between its timer firing and the interrupt being taken), then has
the program turn the GIC distributor and the timer off (both lines low) and loads the snapshot.
Loading must leave the CPU's IRQ line high again, so the loop runs on. It did not when the CPU's
state restore drove the timer's output line into the GIC before the GIC's own state was loaded:
that lowered the CPU's line, and the GIC then loaded the timer's input as already high, so nothing
raised it again and the WFI slept for good (the guest hung after loadvm).
"""
import base64
import os
import struct
import sys
import tempfile
import time

PANDA_TEST = dict(area="snapshot", tier="guest", fixture="none", arches=["aarch64"], timeout=300)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "programs"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bare_programs import PROGRAMS  # noqa: E402
from mkbusybox import empty_qcow2  # noqa: E402

from pandare2 import Panda  # noqa: E402

prog = PROGRAMS["aarch64"]
L = prog["labels"]
tmp = tempfile.mkdtemp(prefix="timer_loadvm-")
elf = os.path.join(tmp, "prog.elf")
with open(elf, "wb") as f:
    f.write(base64.b64decode(prog["elf"]))
qcow = os.path.join(tmp, "snap.qcow2")
empty_qcow2(qcow, 16 << 20)

panda = Panda(arch="aarch64", mem="128M", qcow=qcow,
              extra_args=["-M", "virt", "-cpu", "cortex-a57", "-kernel", elf, "-display", "none"])
failed = []


def word(label, size=8):
    return struct.unpack("<Q" if size == 8 else "<I", panda.physical_memory_read(L[label], size))[0]


def wait_for(cond, what, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    failed.append(f"timed out waiting for {what}")
    return False


def progress(what):
    """The loop's count goes up by at least 100 within 2 s."""
    c0 = word("count")
    if not wait_for(lambda: word("count") >= c0 + 100, f"the loop to run {what}", 2):
        failed[-1] += f" (count stayed at {word('count')}, was {c0})"
        return False
    return True


@panda.queue_blocking
def drive():
    try:
        if not wait_for(lambda: word("count") > 1000, "the program's loop"):
            return
        panda.snap("timer")
        if not progress("after the snapshot"):
            return
        panda.physical_memory_write(L["park_flag"], struct.pack("<I", 1))
        if not wait_for(lambda: word("parked", 4) == 1, "the program to park"):
            return
        for n in range(3):
            panda.revert_sync("timer")
            if word("parked", 4) != 0:
                failed.append(f"revert {n}: the snapshot's RAM wasn't loaded (parked is set)")
                return
            if not progress(f"after revert {n}: the timer's pending IRQ didn't wake WFI"):
                return
            panda.physical_memory_write(L["park_flag"], struct.pack("<I", 1))
            if not wait_for(lambda: word("parked", 4) == 1, f"the program to park after revert {n}"):
                return
    finally:
        panda.end_analysis()


panda.run()
for f in failed:
    print("FAIL", f)
print("timer_loadvm", "FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
