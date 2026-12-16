"""Host reads of user memory from S-mode while sstatus.SUM is clear, on a RISC-V kernel.

Run: panda-python tests/riscv_sum_read.py <images>/busybox-<arch>.json [--count N]
(a tests/testmachine.py machine: riscv64, riscv32)

Linux keeps sstatus.SUM clear while it runs and sets it only inside its user-copy routines, so a
debug walk with the CPU's own regime (S-mode, SUM clear) refused every user page. A debug access
must read what the kernel can reach; tests/riscv_sum_bare.py makes the case without an OS.

The guest writes a marker to a file N times (default 200). At each write the test reads the user
buffer in two places:
- syscalls2's system-call entry callback (on_all_sys_enter, the write call);
- a hook at the kernel's vfs_write (S-mode, SUM clear; its address from /proc/kallsyms).
In each, through cpu_memory_rw_debug (gdbstub's path, and the engine's system-call argument
reads), the plugin API's qemu_plugin_read_memory_vaddr (the same translation),
panda.virtual_memory_read (the kernel's view) and panda.guest.read_virt_user (the user-access
path). Checks:
- every read returns the marker, in both places;
- the vfs_write hook ran in S-mode with SUM clear (the case is there);
- a debug write (cpu_memory_rw_debug) to the buffer at vfs_write reaches the file.
"""
import argparse
import sys

from testlib import Checks, progress
from testmachine import Agent, Machine

PANDA_TEST = dict(area="mem", tier="guest", fixture="testmachine", arches=["riscv64", "riscv32"],
                  plugins=["syscalls2"], timeout=600)

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--count", type=int, default=200)
opt = ap.parse_args()

MARK = b"riscv-sum-user-read-marker-0123456789"
REPL = b"RISCV-SUM-DEBUG-WROTE-THIS-ABCDEFGHIJ"
assert len(MARK) == len(REPL)
MSTATUS_SUM = 1 << 18
PRV_S = 1
WRITE = 64            # the generic system-call table's write (riscv32 and riscv64)

machine = Machine(opt.image)
arch = machine.arch
C = Checks(arch)
panda = machine.panda()
agent = Agent(panda)
ffi, L = panda.ffi, panda.libpanda
READERS = ("debug", "plugin", "kernel", "user")


def fresh():
    return dict(events=0, smode_nosum=0, priv={}, **{r: 0 for r in READERS},
                bad={r: [] for r in READERS})


st = dict(on=False, write_once=False, wrote=None, enter=fresh(), vfs=fresh())


def read_all(cpu, addr, n):
    out = {}
    buf = ffi.new("uint8_t[]", n)
    out["debug"] = (bytes(ffi.buffer(buf, n))
                    if L.cpu_memory_rw_debug(cpu, addr, buf, n, False) == 0 else "refused")
    b = L.g_byte_array_new()
    try:
        out["plugin"] = (bytes(ffi.buffer(b.data, b.len))
                         if L.qemu_plugin_read_memory_vaddr(addr, b, n) else "refused")
    finally:
        L.g_byte_array_free(b, True)
    try:
        out["kernel"] = bytes(panda.virtual_memory_read(cpu, addr, n))
    except ValueError as e:
        out["kernel"] = repr(e)
    try:
        out["user"] = panda.guest.read_virt_user(cpu, addr, n)
    except Exception as e:  # noqa: BLE001 - GuestWriteFault, reported
        out["user"] = repr(e)
    return out


def observe(where, cpu, addr, n):
    s = st[where]
    s["events"] += 1
    env = panda.cpu_env(cpu)
    s["priv"][int(env.priv)] = s["priv"].get(int(env.priv), 0) + 1
    if env.priv == PRV_S and not env.mstatus & MSTATUS_SUM:
        s["smode_nosum"] += 1
    for r, got in read_all(cpu, addr, n).items():
        if got == MARK:
            s[r] += 1
        elif len(s["bad"][r]) < 2:
            s["bad"][r].append(repr(got))


panda.load_plugin("syscalls2", {"load-info": False})


@panda.ppp("syscalls2", "on_all_sys_enter")
def enter(cpu, pc, callno):
    if not st["on"] or callno != WRITE:
        return
    # the "syscall" convention's argument 0 is the call number
    if panda.arch.get_arg(cpu, 3, convention="syscall") == len(MARK):
        observe("enter", cpu, panda.arch.get_arg(cpu, 2, convention="syscall"), len(MARK))


def vfs_write(cpu, tb, h):
    buf = panda.arch.get_arg(cpu, 1, convention="linux_kernel")
    count = panda.arch.get_arg(cpu, 2, convention="linux_kernel")
    if not st["on"] or count != len(MARK):
        return
    observe("vfs", cpu, buf, count)
    if st["write_once"]:
        st["write_once"] = False
        b = ffi.new("uint8_t[]", REPL)
        st["wrote"] = L.cpu_memory_rw_debug(cpu, buf, b, len(REPL), True) == 0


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
    progress(f"{opt.count} writes of the marker; user memory read at entry and at vfs_write")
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
want = opt.count + 1
for where, what in (("enter", "the system-call entry callback"), ("vfs", "the vfs_write hook")):
    s = st[where]
    C.check(f"{what} saw every write", R["rc"] == 0 and R["rc2"] == 0 and s["events"] == want,
            dict(rc=R["rc"], rc2=R["rc2"], events=s["events"], expected=want, priv=s["priv"]))
    for r, name in (("debug", "cpu_memory_rw_debug"), ("plugin", "qemu_plugin_read_memory_vaddr"),
                    ("kernel", "panda.virtual_memory_read"), ("user", "guest.read_virt_user")):
        C.check(f"{what}: every {name} read of the user buffer returns it",
                s[r] == s["events"], dict(ok=s[r], failed=s["events"] - s[r], first=s["bad"][r]))
C.check("the vfs_write hook ran in S-mode with SUM clear", st["vfs"]["smode_nosum"] == want,
        dict(smode_nosum=st["vfs"]["smode_nosum"], priv=st["vfs"]["priv"]))
C.check("a debug write to the user buffer reaches the file", st["wrote"] is True and R["file"] == REPL,
        dict(write=st["wrote"], file=R["file"]))
summary = " ".join(f"{w}:{r}={st[w][r]}/{st[w]['events']}" for w in ("enter", "vfs") for r in READERS)
sys.exit(C.report(f"RISCV_SUM_READ arch={arch} count={opt.count} {summary} "
                  f"enter_priv={st['enter']['priv']}"))
