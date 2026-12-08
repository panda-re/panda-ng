"""syscalls2 on the targets the engine has no system-call form for (riscv32, loongarch64): no guest
needed, only the firmware runs. The check: syscalls2 loads and the firmware runs under it. Today
it refuses to load ("not currently supported"), which aborts the process, so the load runs in a
child process. A gap: GAP while it fails, XPASS once syscalls2 supports the
target (then give the target a guest test: tests/syscall_truth.py needs a machine for it, and
riscv32 has no kernel and busybox build yet).

Run: panda-python tests/syscalls_targets.py <arch>
"""
import os
import subprocess
import sys

from testlib import Checks

PANDA_TEST = dict(area="syscalls", tier="harness", plugins=["syscalls2"], args=["{arch}"],
                  arches=["riscv32", "loongarch64"], timeout=300)

GAPS = {"syscalls2 loads": "no engine pairing site and no syscalls2 profile for the target"}

arch = sys.argv[1]
if sys.argv[2:3] == ["--child"]:
    from pandare2 import Panda
    bits = 64 if "64" in arch else 32
    panda = Panda(arch=arch, mem="256M", os_version=f"linux-{bits}-generic",
                  extra_args=["-M", "virt", "-display", "none", "-nodefaults"])
    panda.load_plugin("syscalls2")
    blocks = [0]

    @panda.cb_before_block_exec
    def bbe(cpu, tb):
        blocks[0] += 1
        if blocks[0] == 20000:
            panda.end_analysis()

    panda.run()
    print(f"SYSCALLS_TARGETS loaded, {blocks[0]} blocks")
    sys.exit(0)

C = Checks(arch, GAPS)
try:
    p = subprocess.run([sys.executable, os.path.abspath(__file__), arch, "--child"],
                       capture_output=True, text=True, timeout=250)
    out, rc = p.stdout + p.stderr, p.returncode
except subprocess.TimeoutExpired as e:
    out, rc = str(e.stdout or "") + str(e.stderr or ""), "timeout"
print("the child's output:", *out.splitlines()[-10:], sep="\n  ")
C.check("syscalls2 loads", rc == 0 and "SYSCALLS_TARGETS loaded" in out, f"rc {rc}")
sys.exit(C.report(f"SYSCALLS_TARGETS arch={arch}"))
