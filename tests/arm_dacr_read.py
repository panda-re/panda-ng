"""Host reads of user memory from a kernel-mode callback while the user domain is "no access".

Run: panda-python tests/arm_dacr_read.py <images>/busybox-<arch>.json [--count N]
(a tests/testmachine.py machine: arm, aarch64)

Kernels built with CONFIG_CPU_SW_DOMAIN_PAN set the ARM user domain to "no access" in DACR on
every kernel entry and open it only inside their uaccess routines, so at a system call's entry
the short-descriptor walk refuses every user address with a domain fault. A debug access checks
no access permissions; the domain is one, so a debug walk must not refuse it either.

The guest writes a marker to a file N times (default 200); at each call of the kernel's vfs_write
for it (a hook in kernel code, its address from /proc/kallsyms) the test reads the user buffer through the debug path (panda.virtual_memory_read:
cpu_memory_rw_debug's translation) and through the user-access path (panda.guest.read_virt_user,
which opens the domain as the kernel's uaccess routines do), with the user domain "no access":
as the kernel left it if it was, otherwise set so for the reads and put back after (a kernel
with long-descriptor tables, LPAE, has no domains: the reads run as they are). Without an OS,
tests/arm_dacr_bare.py makes the case on both short-descriptor walks. Checks, on
arm:
- the hook saw the user domain "no access" (natively or as set);
- every debug read returns the marker;
- every user-access read returns the marker, and DACR is as it was after it;
- a debug write to the buffer (the marker replaced, same length) reaches the file.
On aarch64 (translation tables without domains) the same reads and write, as a control.
"""
import argparse
import sys

from testlib import Checks, progress
from testmachine import Agent, Machine

PANDA_TEST = dict(area="mem", tier="guest", fixture="testmachine",
                  arches=["arm", "aarch64"], timeout=600)

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
ap.add_argument("--count", type=int, default=200)
opt = ap.parse_args()

MARK = b"dacr-user-read-marker-0123456789abcdef"
REPL = b"DACR-DEBUG-WROTE-THIS-0123456789ABCDEF"
assert len(MARK) == len(REPL)
USER_DOMAIN = 1          # Linux's DOMAIN_USER on ARM

machine = Machine(opt.image, smp=opt.smp)
arch = machine.arch
C = Checks(arch)
panda = machine.panda()
agent = Agent(panda)

st = dict(lpae=0, on=False, write_once=False, events=0, native=0, forced=0, debug_ok=0, debug_bad=[],
          user_ok=0, user_bad=[], dacr_kept=0, wrote=None)


def user_noaccess(dacr):
    return (dacr >> (2 * USER_DOMAIN)) & 3 == 0


def set_dacr(cpu, value):
    panda.cpu_env(cpu).cp15.dacr_ns = value
    panda.guest.env_sync(cpu)         # rebuilds hflags and flushes the TLB, as a DACR write does


def read_debug(cpu, addr, n):
    try:
        return bytes(panda.virtual_memory_read(cpu, addr, n))
    except ValueError as e:
        return e


def read_user(cpu, addr, n):
    try:
        return panda.guest.read_virt_user(cpu, addr, n)
    except Exception as e:      # GuestWriteFault
        return e


def vfs_write(cpu, tb, h):
    buf = panda.arch.get_arg(cpu, 1, convention="linux_kernel")
    count = panda.arch.get_arg(cpu, 2, convention="linux_kernel")
    if not st["on"] or count != len(MARK):
        return
    st["events"] += 1
    saved = None
    if arch == "arm":
        env = panda.cpu_env(cpu)
        dacr = env.cp15.dacr_ns
        if (env.cp15.tcr_el[1] >> 31) & 1:      # TTBCR.EAE: long descriptors, no domains
            st["lpae"] += 1
        elif user_noaccess(dacr):
            st["native"] += 1
        else:
            saved = dacr
            set_dacr(cpu, dacr & ~(3 << (2 * USER_DOMAIN)))
            st["forced"] += 1
        before = panda.cpu_env(cpu).cp15.dacr_ns
    got = read_debug(cpu, buf, count)
    if got == MARK:
        st["debug_ok"] += 1
    elif len(st["debug_bad"]) < 3:
        st["debug_bad"].append(repr(got))
    got = read_user(cpu, buf, count)
    if got == MARK:
        st["user_ok"] += 1
    elif len(st["user_bad"]) < 3:
        st["user_bad"].append(repr(got))
    if arch == "arm" and panda.cpu_env(cpu).cp15.dacr_ns == before:
        st["dacr_kept"] += 1
    if st["write_once"]:
        st["write_once"] = False
        try:
            panda.virtual_memory_write(cpu, buf, REPL)
            st["wrote"] = True
        except ValueError as e:
            st["wrote"] = repr(e)
    if saved is not None:
        set_dacr(cpu, saved)


R = {}


@panda.queue_blocking
def drive():
    machine.revert(panda, agent)
    rc, o = agent.run("grep -E ' [tT] vfs_write$' /proc/kallsyms")
    words = o.decode(errors="replace").split()
    if rc != 0 or not words:
        R["kallsyms"] = (rc, o)
        panda.end_analysis()
        return
    panda.hook(int(words[0], 16), kernel=True)(vfs_write)
    st["on"] = True
    progress(f"{opt.count} writes of the marker; user memory read at each write's entry")
    R["rc"] = agent.run(f"i=0; while [ $i -lt {opt.count} ]; do echo -n {MARK.decode()} > /tmp/m; "
                        "i=$((i+1)); done")[0]
    st["write_once"] = True
    R["rc2"] = agent.run(f"echo -n {MARK.decode()} > /tmp/w")[0]
    st["on"] = False
    R["file"] = agent.get("/tmp/w")
    panda.end_analysis()


panda.run()

if "file" not in R:
    C.check("the workload ran", False, R.get("kallsyms", "the guest stopped before it"))
    sys.exit(C.report())
n = st["events"]
C.check("the workload ran and the hook saw every write",
        R["rc"] == 0 and R["rc2"] == 0 and n == opt.count + 1,
        dict(rc=R["rc"], rc2=R["rc2"], events=n, expected=opt.count + 1))
if arch == "arm":
    # A kernel with long-descriptor tables (LPAE) has no domains: the case is not there to make
    C.check("the kernel-mode hook saw the user domain no access (or LPAE tables, without domains)",
            st["native"] + st["forced"] + st["lpae"] == n,
            dict(native=st["native"], set_by_test=st["forced"], lpae=st["lpae"]))
C.check("every debug read of the user buffer returns it (cpu_memory_rw_debug)",
        st["debug_ok"] == n, dict(ok=st["debug_ok"], failed=n - st["debug_ok"],
                                  first=st["debug_bad"]))
C.check("every user-access read of the buffer returns it (guest.read_virt_user)",
        st["user_ok"] == n, dict(ok=st["user_ok"], failed=n - st["user_ok"], first=st["user_bad"]))
if arch == "arm":
    C.check("the user-access read leaves DACR as it was", st["dacr_kept"] == n,
            dict(kept=st["dacr_kept"], events=n))
C.check("a debug write to the user buffer reaches the file", st["wrote"] is True and R["file"] == REPL,
        dict(write=st["wrote"], file=R["file"]))
sys.exit(C.report(f"ARM_DACR_READ arch={arch} count={opt.count} native={st['native']} "
                  f"forced={st['forced']} lpae={st['lpae']}"))
