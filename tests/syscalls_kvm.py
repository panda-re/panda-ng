"""syscalls2 under KVM: the engine's system-call pairing is TCG's (its sites are in the translator),
so under KVM no call traps. A consumer must hear that: syscalls2 refuses to load, or warns that it
will report nothing, or reports the calls; it must not load quietly and report none.

Run: panda-python tests/syscalls_kvm.py <images>/busybox-x86_64.json
(a tests/testmachine.py machine's kernel and initramfs, booted with accel="kvm" for 20 s: the
machine's snapshot is TCG's; needs /dev/kvm). The guest part runs in a child process, whose output (the
plugin's messages) and exit status the checks read.
"""
import argparse
import os
import re
import subprocess
import sys

from testlib import Checks
from testmachine import Agent, Machine

PANDA_TEST = dict(area="syscalls", tier="guest", fixture="testmachine", arches=["x86_64"],
                  plugins=["syscalls2"], timeout=600)

GAPS = {"under KVM, syscalls2 refuses, warns, or reports the calls":
        "syscalls2 loads under KVM and reports no calls, silently"}

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--child", action="store_true")
opt = ap.parse_args()
BOOT = 20

if opt.child:
    # The test machine's kernel and initramfs, booted (the snapshot is TCG's, and nobody answers the
    # agent's hypercalls): its init mounts, installs busybox's applets and polls, all through
    # system calls, for BOOT seconds
    import shutil
    import tempfile
    import threading
    from pandare2 import Panda
    machine = Machine(opt.image)
    tmp = tempfile.mkdtemp(prefix="syscalls_kvm-")
    shutil.copy(machine.snapshot, os.path.join(tmp, "disk.qcow2"))
    generic = machine.generic(os.path.join(tmp, "disk.qcow2"), os.path.join(tmp, "console.log"))
    generic["snapshot"] = None
    panda = Panda(generic=generic, accel="kvm")
    n = [0]
    print("KVMTEST: loading syscalls2", flush=True)
    panda.load_plugin("syscalls2")
    print("KVMTEST: loaded", flush=True)

    @panda.ppp("syscalls2", "on_all_sys_enter2", name="kvm_enter")
    def enter(cpu, pc, call, ctx):
        n[0] += 1

    threading.Timer(BOOT, panda.end_analysis).start()
    panda.run()
    with open(os.path.join(tmp, "console.log"), errors="replace") as f:
        booted = "panda agent: ready" in f.read()
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"KVMTEST: booted {booted} calls {n[0]}", flush=True)
    sys.exit(0)

if not os.access("/dev/kvm", os.R_OK | os.W_OK):
    print("syscalls_kvm: no access to /dev/kvm")
    print("SYSCALLS_KVM skipped")
    sys.exit(0)
C = Checks("x86_64", GAPS)
try:
    p = subprocess.run([sys.executable, os.path.abspath(__file__), opt.image, "--child"],
                       capture_output=True, text=True, timeout=500)
    out, rc = p.stdout + p.stderr, p.returncode
except subprocess.TimeoutExpired as e:
    out, rc = str(e.stdout or "") + str(e.stderr or ""), "timeout"
print("the child's output:", *out.splitlines()[-30:], sep="\n  ")
loaded = "KVMTEST: loaded" in out
m = re.search(r"KVMTEST: booted (\w+) calls (\d+)", out)
booted, calls = (m[1] == "True", int(m[2])) if m else (False, None)
# what syscalls2 and the engine's system-call code said about KVM
said = [ln for ln in out.splitlines() if not ln.startswith("KVMTEST") and re.search(r"kvm|KVM", ln)
        and re.search(r"syscall", ln)]
refused = not loaded and re.search(r"syscalls2", out) is not None
warned = loaded and bool(said)
C.check("under KVM, the guest booted to its init (or syscalls2 refused before it)",
        refused or booted, dict(rc=rc, loaded=loaded, booted=booted))
C.check("under KVM, syscalls2 refuses, warns, or reports the calls",
        refused or warned or (calls or 0) > 0,
        dict(rc=rc, loaded=loaded, calls=calls, messages=said[:5]))
sys.exit(C.report("SYSCALLS_KVM"))
