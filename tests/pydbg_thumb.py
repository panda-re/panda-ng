"""panda.dbg disassembles Arm and Thumb code in the mode the vCPU is in, bare metal.

Run: panda-python tests/pydbg_thumb.py [arm|aarch64]

On the virt board's Cortex-A15 (for aarch64: the same 32-bit CPU in the aarch64 engine), a loop of
Arm code calls a Thumb function with 2- and 4-byte instructions. Single steps go around it twice;
at each stop the instruction at pc must be the one the program has there, CPSR's T bit must be the
mode's, and the context view must show it. The mode can also be given (thumb=, an odd address).
next() steps over the call, and finish() out of the function. A DAP client that attaches before
panda.run() with stopOnEntry stops the machine as it starts.
"""
import sys
import tempfile

from dapclient import Client
from testlib import Checks

from pandare2 import Panda

PANDA_TEST = dict(area="debugger", tier="guest", fixture="none", arches=["arm"], timeout=300)

BASE = 0x40200000            # past the device tree
CODE = bytes.fromhex("010080e2" "000000fa" "fcffffea"   # Arm
                     "0521" "03eb0402" "7047")          # Thumb
# address: (text, Thumb)
PROGRAM = {BASE: ("add r0, r0, #1", 0), BASE + 4: ("blx #0x4020000c", 0), BASE + 8: ("b #0x40200000", 0),
           BASE + 12: ("movs r1, #5", 1), BASE + 14: ("add.w r2, r3, r4", 1), BASE + 18: ("bx lr", 1)}

arch = sys.argv[1] if len(sys.argv) > 1 else "arm"
image = tempfile.NamedTemporaryFile(suffix=".bin")
image.write(CODE)
image.flush()
panda = Panda(arch=arch, mem="64M", extra_args=[
    "-M", "virt", "-cpu", "cortex-a15", "-display", "none",
    "-device", f"loader,file={image.name},addr={BASE:#x},force-raw=on",
    "-device", f"loader,addr={BASE:#x},cpu-num=0"])
C = Checks(arch)
early = Client(panda.dbg.serve_dap(port=0).address)
early.attach(stopOnEntry=True)
C.check("dap: attached before the machine starts, a breakpoint too",
        early.ok("threads")["threads"] == [] and early.ok("setInstructionBreakpoints", breakpoints=[
            {"instructionReference": "0x1000", "condition": "$r0 == 1"}])["breakpoints"][0]["verified"])


@panda.queue_blocking
def drive():
    try:
        dbg = panda.dbg
        e = early.event("stopped")
        C.check("dap: stopOnEntry stops it when it starts", e and e["reason"] == "pause" and
                early.ok("threads")["threads"] == [{"id": 1, "name": "vCPU 0"}], e)
        early.ok("disconnect", suspendDebuggee=True)
        seen, wrong = set(), []
        for _ in range(2 * len(PROGRAM)):
            s = dbg.step()
            text, thumb = PROGRAM.get(s.pc, (None, None))
            seen.add(s.pc)
            got = dbg.disas(n=1)
            view = [ln for ln in dbg.context_text("code").splitlines() if ln.startswith("=>")]
            if got != [f"{s.pc:#x}: {text}"] or dbg.reg("CPSR") >> 5 & 1 != thumb or \
                    len(view) != 1 or not view[0].endswith(text):
                wrong.append((hex(s.pc), got, hex(dbg.reg("CPSR")), view))
        C.check("every instruction of the loop, in its mode", seen == set(PROGRAM) and not wrong,
                ([hex(p) for p in sorted(seen)], wrong))
        want = [f"{a:#x}: {t}" for a, (t, thumb) in PROGRAM.items() if thumb]
        C.check("thumb=True", dbg.disas(BASE + 12, 3, thumb=True) == want,
                dbg.disas(BASE + 12, 3, thumb=True))
        C.check("an odd address is Thumb", dbg.disas(BASE + 13, 3) == want, dbg.disas(BASE + 13, 3))
        C.check("thumb=False", dbg.disas(BASE, 1, thumb=False) == [f"{BASE:#x}: add r0, r0, #1"],
                dbg.disas(BASE, 1, thumb=False))
        regs = dbg.reg_groups()
        C.check("32-bit registers", len(regs["general"]) == 15 and
                {r.size for r in regs["general"]} == {4} and regs["special"][0].name == "PC", regs)
        while dbg.pc() != BASE + 4:
            dbg.step()
        s = dbg.next(timeout=10)
        C.check("next() over a call from Arm to Thumb", s.pc == BASE + 8 and s.reason == "step", s)
        for at in (BASE + 12, BASE + 14):
            while dbg.pc() != at:
                dbg.step()
            s = dbg.finish(timeout=10)
            C.check(f"finish() from Thumb to Arm, from {at:#x}", s.pc == BASE + 8 and
                    dbg.reg("CPSR") >> 5 & 1 == 0, s)
        view = dbg.context_text()
        print(view, flush=True)
        C.check("the whole view", "unavailable" not in view and "CPSR" in view, view)
        dbg.cont()
    except Exception:
        import traceback
        C.check("no exception", False, traceback.format_exc())
    finally:
        panda.end_analysis()


panda.run()
sys.exit(C.report("PYDBG_THUMB"))
