"""panda.dbg under KVM: interrupt, inspect, step and continue work, or refuse with a clear error;
breakpoints (address hooks, TCG only) refuse.

Run: panda-python tests/pydbg_kvm.py <images>/busybox-x86_64.json
(a tests/testmachine.py machine's kernel and initramfs, booted with accel="kvm": the
machine's snapshot is TCG's, and the test doesn't need the agent; needs /dev/kvm). The guest part runs in a child
process, so a crash or hang is a failed check, not a lost test. The child prints one DBGKVM line
per step; the checks read them.
- breakpoint(): raises NotImplementedError;
- interrupt() twice, a few seconds apart: each a debug stop with reason "interrupt", the registers
  the state KVM holds, synchronized at the stop (not the reset state);
- read() at pc: the code bytes (not all zero);
- context_text(): every section of the view;
- step(): moves pc (reason "step") or raises RuntimeError naming KVM;
- next(), finish(): raise NotImplementedError, and the VM stays stopped;
- cont(): the guest runs on (a later interrupt stops it again at a fresh state).
"""
import argparse
import os
import re
import subprocess
import sys

from testlib import Checks
from testmachine import Machine

PANDA_TEST = dict(area="debugger", tier="guest", fixture="testmachine", arches=["x86_64"],
                  timeout=600)

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--child", action="store_true")
opt = ap.parse_args()
BOOT = 8


def child():
    import shutil
    import tempfile
    import threading
    import time
    from pandare2 import Panda
    machine = Machine(opt.image)
    tmp = tempfile.mkdtemp(prefix="pydbg_kvm-")
    shutil.copy(machine.snapshot, os.path.join(tmp, "disk.qcow2"))
    generic = machine.generic(os.path.join(tmp, "disk.qcow2"), os.path.join(tmp, "console.log"))
    generic["snapshot"] = None
    panda = Panda(generic=generic, accel="kvm")
    dbg = panda.dbg

    def say(*a):
        print("DBGKVM:", *a, flush=True)

    try:
        dbg.breakpoint(0xffffffff81000000, kernel=True)
        say("breakpoint ok")
    except NotImplementedError as e:
        say("breakpoint refused", repr(str(e)))
    except Exception as e:
        say("breakpoint other", type(e).__name__, repr(str(e)))

    @panda.queue_blocking
    def drive():
        try:
            for i in range(2):
                time.sleep(BOOT if i == 0 else 3)
                dbg.interrupt()
                s = dbg.wait(30)
                if s is None:
                    say(f"stop{i} none")
                    break
                r = dbg.regs()
                say(f"stop{i} reason={s.reason} pc={s.pc:#x} rsp={r['RSP']:#x}")
                v = dbg.context_text()
                say(f"view{i} kind={s.kind.value} sections={v.count('--- ')} "
                    f"unavailable={v.count('unavailable')} here={v.count('=> ')} "
                    f"flags={dbg.reg('RFLAGS'):#x}")
                code = dbg.read(s.pc, 16)
                say(f"code{i} {code.hex()}")
                try:
                    t = dbg.step()
                    say(f"step{i} reason={t.reason} pc={t.pc:#x}")
                except RuntimeError as e:
                    say(f"step{i} refused", repr(str(e)))
                except Exception as e:
                    say(f"step{i} other", type(e).__name__, repr(str(e)))
                for fn in (dbg.next, dbg.finish):
                    try:
                        say(f"{fn.__name__}{i} ran", fn(timeout=5))
                    except NotImplementedError as e:
                        say(f"{fn.__name__}{i} refused", dbg.stop_info is not None, repr(str(e)))
                dbg.cont()
                say(f"cont{i} ok")
        except Exception as e:
            say("error", type(e).__name__, repr(str(e)))
        finally:
            panda.end_analysis()

    threading.Timer(BOOT + 30, panda.end_analysis).start()
    panda.run()
    shutil.rmtree(tmp, ignore_errors=True)
    say("done")
    sys.exit(0)


if opt.child:
    child()

if not os.access("/dev/kvm", os.R_OK | os.W_OK):
    print("pydbg_kvm: no access to /dev/kvm")
    print("PYDBG_KVM skipped")
    sys.exit(0)
C = Checks("x86_64")
try:
    p = subprocess.run([sys.executable, os.path.abspath(__file__), opt.image, "--child"],
                       capture_output=True, text=True, timeout=300)
    out, rc = p.stdout + p.stderr, p.returncode
except subprocess.TimeoutExpired as e:
    out, rc = str(e.stdout or "") + str(e.stderr or ""), "timeout"
print("the child's output:", *[ln for ln in out.splitlines() if "DBGKVM" in ln][-20:],
      *out.splitlines()[-8:], sep="\n  ")
lines = {ln.split()[1]: ln for ln in out.splitlines() if ln.startswith("DBGKVM:") and
         len(ln.split()) > 1}
C.check("the child ran to the end", rc == 0 and "done" in lines, dict(rc=rc))
C.check("breakpoint() refuses under KVM (NotImplementedError)",
        "refused" in lines.get("breakpoint", ""), lines.get("breakpoint"))
C.check("no error in the session", "error" not in lines, lines.get("error"))
pcs = []
for i in range(2):
    st = lines.get(f"stop{i}", "")
    m = re.search(r"reason=(\S+) pc=(0x[0-9a-f]+) rsp=(0x[0-9a-f]+)", st)
    pc = int(m[2], 16) if m else 0
    rsp = int(m[3], 16) if m else 0
    pcs.append(pc)
    C.check(f"interrupt {i}: a debug stop, reason interrupt", bool(m) and m[1] == "interrupt", st)
    # the guest is a booted Linux: the vCPU is in the kernel (idle) or user space, never at the
    # reset vector with a zero stack: the registers are KVM's, synchronized at the stop
    C.check(f"interrupt {i}: registers are the vCPU's (not the reset state)",
            pc not in (0, 0xfff0) and rsp != 0, st)
    v = lines.get(f"view{i}", "")
    C.check(f"interrupt {i}: the context view, whole", "kind=interrupt sections=3 unavailable=0 here=1"
            in v, v)
    code = lines.get(f"code{i}", "")
    C.check(f"interrupt {i}: read() at pc returns the code", bool(re.search(r"[1-9a-f]", code.split()[-1]))
            if code else False, code)
    stp = lines.get(f"step{i}", "")
    ms = re.search(r"reason=step pc=(0x[0-9a-f]+)", stp)
    C.check(f"interrupt {i}: step() moves pc or refuses naming KVM",
            (ms is not None and int(ms[1], 16) != pc) or ("refused" in stp and "KVM" in stp), stp)
    C.check(f"interrupt {i}: next() and finish() refuse, the VM still stopped",
            all("refused True" in lines.get(f"{n}{i}", "") for n in ("next", "finish")),
            (lines.get(f"next{i}"), lines.get(f"finish{i}")))
    C.check(f"interrupt {i}: cont() resumes", f"cont{i}" in lines, lines.get(f"cont{i}"))
sys.exit(C.report("PYDBG_KVM"))
