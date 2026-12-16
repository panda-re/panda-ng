"""Debug reads and writes of user pages from S-mode with sstatus.SUM clear, bare metal.

Run: panda-python tests/riscv_sum_bare.py [--arch riscv64|riscv32]

Linux keeps sstatus.SUM clear while it runs and sets it only inside its user-copy routines, so
S-mode code can't touch a user page (PTE U=1) outside them. A debug access (gdbstub,
cpu_memory_rw_debug, the plugin API's qemu_plugin_read_memory_vaddr, the engine's system-call
argument reads) is not the CPU's access: it must translate a user address from S-mode, as the
kernel's own user-copy routines would. tests/riscv_sum_read.py does it on a kernel. This test builds
the case without an OS: on the virt board (no firmware), at the first block, it writes page tables
into RAM (Sv39 on riscv64, Sv32 on riscv32) with a user page and a supervisor page, points satp at
them, puts the CPU in S-mode, all from the callback, and puts the CPU back before it returns.
Checks, with SUM clear and with SUM set:
- cpu_memory_rw_debug and qemu_plugin_read_memory_vaddr read the user page and the supervisor page;
- a debug write (cpu_memory_rw_debug) reaches the user page;
- the CPU's own access to the user page (QEMU_PLUGIN_VADDR_CURRENT, no fault raised) is refused
  with SUM clear and allowed with SUM set;
- panda.virtual_memory_read (the kernel's view) reads both.
In U-mode the debug read of the user page works and of the supervisor page is refused. On riscv64,
the same in VS-mode (the H extension: virt_enabled, vsatp, hgatp Bare).
"""
import argparse
import sys

from testlib import Checks

from pandare2 import Panda

PANDA_TEST = dict(area="mem", tier="guest", fixture="none", arches=["riscv64", "riscv32"],
                  args=["--arch", "{arch}"], timeout=300)

ap = argparse.ArgumentParser()
ap.add_argument("--arch", default="riscv64", choices=["riscv64", "riscv32"])
opt = ap.parse_args()
arch = opt.arch
rv64 = arch == "riscv64"

RAM = 0x80000000
ROOT = RAM + 0x100000       # page tables, one 4 KB page per level
USER_PA = RAM + 0x200000
SUPER_PA = RAM + 0x201000
USER_VA = 0x10000000
SUPER_VA = 0x10001000
V, R_, W, U, A, D = 1, 2, 4, 16, 64, 128
MSTATUS_SUM = 1 << 18
PRV_U, PRV_S = 0, 1
MARK = b"riscv-sum-debug-read-marker-0123"
REPL = b"RISCV-SUM-DEBUG-WROTE-THIS-ABCDE"
assert len(MARK) == len(REPL)

panda = Panda(arch=arch, mem="64M",
              extra_args=["-M", "virt", "-cpu", ("rv64" if rv64 else "rv32") + ",pmp=false", "-bios", "none",
                          "-display", "none"])
ffi, L = panda.ffi, panda.libpanda
C = Checks(arch)
R = {}


def tables():
    """The user page at USER_VA, the supervisor page at SUPER_VA; returns satp's mode and PPN."""
    if rv64:   # Sv39: three levels of 512 8-byte entries
        l2, l1, l0 = ROOT, ROOT + 0x1000, ROOT + 0x2000
        ent = 8
        t2, t1, t0 = bytearray(4096), bytearray(4096), bytearray(4096)
        put = lambda t, i, v: t.__setitem__(slice(i * ent, i * ent + ent), v.to_bytes(ent, "little"))
        put(t2, (USER_VA >> 30) & 0x1ff, ((l1 >> 12) << 10) | V)
        put(t1, (USER_VA >> 21) & 0x1ff, ((l0 >> 12) << 10) | V)
        put(t0, (USER_VA >> 12) & 0x1ff, ((USER_PA >> 12) << 10) | V | R_ | W | U | A | D)
        put(t0, (SUPER_VA >> 12) & 0x1ff, ((SUPER_PA >> 12) << 10) | V | R_ | W | A | D)
        for at, t in ((l2, t2), (l1, t1), (l0, t0)):
            panda.physical_memory_write(at, bytes(t))
        return (8 << 60) | (l2 >> 12)
    # Sv32: two levels of 1024 4-byte entries
    l1, l0 = ROOT, ROOT + 0x1000
    t1, t0 = bytearray(4096), bytearray(4096)
    put = lambda t, i, v: t.__setitem__(slice(i * 4, i * 4 + 4), v.to_bytes(4, "little"))
    put(t1, USER_VA >> 22, ((l0 >> 12) << 10) | V)
    put(t0, (USER_VA >> 12) & 0x3ff, ((USER_PA >> 12) << 10) | V | R_ | W | U | A | D)
    put(t0, (SUPER_VA >> 12) & 0x3ff, ((SUPER_PA >> 12) << 10) | V | R_ | W | A | D)
    for at, t in ((l1, t1), (l0, t0)):
        panda.physical_memory_write(at, bytes(t))
    return (1 << 31) | (l1 >> 12)


def dbg_read(cpu, va):
    buf = ffi.new("uint8_t[]", len(MARK))
    if L.cpu_memory_rw_debug(cpu, va, buf, len(MARK), False) != 0:
        return "refused"
    return bytes(ffi.buffer(buf, len(MARK)))


def dbg_write(cpu, va, pa):
    buf = ffi.new("uint8_t[]", REPL)
    if L.cpu_memory_rw_debug(cpu, va, buf, len(REPL), True) != 0:
        return "refused"
    return bytes(panda.physical_memory_read(pa, len(REPL)))


def plugin_read(va):
    b = L.g_byte_array_new()
    try:
        if not L.qemu_plugin_read_memory_vaddr(va, b, len(MARK)):
            return "refused"
        return bytes(ffi.buffer(b.data, b.len))
    finally:
        L.g_byte_array_free(b, True)


def cpu_read(va):
    """The CPU's own access in its current mode, no fault raised."""
    b = L.g_byte_array_new()
    try:
        return L.qemu_plugin_read_memory_vaddr_fault(va, b, len(MARK), L.QEMU_PLUGIN_VADDR_CURRENT,
                                                     False)
    finally:
        L.g_byte_array_free(b, True)


def kernel_read(cpu, va):
    try:
        return bytes(panda.virtual_memory_read(cpu, va, len(MARK)))
    except ValueError as e:
        return repr(e)


def case(cpu, env, name, priv, sum_set, virt=False):
    env.priv = priv
    env.virt_enabled = virt
    env.mstatus = (env.mstatus & ~MSTATUS_SUM) | (MSTATUS_SUM if sum_set else 0)
    panda.guest.env_sync(cpu)
    out = {}
    for page, va, pa in (("user", USER_VA, USER_PA), ("super", SUPER_VA, SUPER_PA)):
        panda.physical_memory_write(pa, MARK)
        out[page] = dict(debug=dbg_read(cpu, va), plugin=plugin_read(va), cpu=cpu_read(va),
                         kernel=kernel_read(cpu, va))
        if page == "user":
            out[page]["write"] = dbg_write(cpu, va, pa)
    R[name] = out


@panda.cb_before_block_exec
def first(cpu, tb):
    if R:
        return
    env = panda.cpu_env(cpu)
    saved = (env.priv, env.virt_enabled, env.mstatus, env.satp, env.vsatp, env.hgatp)
    try:
        satp = tables()
        env.satp = satp
        case(cpu, env, "S", PRV_S, False)
        case(cpu, env, "S+SUM", PRV_S, True)
        case(cpu, env, "U", PRV_U, False)
        if rv64 and env.misa_ext & (1 << (ord("H") - ord("A"))):
            # VS-mode: env.mstatus is the guest's sstatus while virt_enabled; G-stage Bare
            env.vsatp, env.hgatp = satp, 0
            case(cpu, env, "VS", PRV_S, False, virt=True)
            case(cpu, env, "VS+SUM", PRV_S, True, virt=True)
    except Exception as e:  # noqa: BLE001 - reported as a check
        R["error"] = repr(e)
    finally:
        (env.priv, env.virt_enabled, env.mstatus, env.satp, env.vsatp, env.hgatp) = saved
        panda.guest.env_sync(cpu)
        panda.end_analysis()


panda.run()

n_cases = 5 if rv64 else 3
C.check("the callback ran every case", "error" not in R and len(R) == n_cases,
        R.get("error", sorted(R)))
OK = L.QEMU_PLUGIN_VADDR_OK
for mode in [m for m in ("S", "S+SUM", "VS", "VS+SUM") if m in R]:
    r = R[mode]
    for page in ("user", "super"):
        C.check(f"{mode}: debug reads of the {page} page see the marker "
                "(cpu_memory_rw_debug, qemu_plugin_read_memory_vaddr)",
                r[page]["debug"] == MARK and r[page]["plugin"] == MARK,
                dict(debug=r[page]["debug"], plugin=r[page]["plugin"]))
        C.check(f"{mode}: the kernel's view (panda.virtual_memory_read) reads the {page} page",
                r[page]["kernel"] == MARK, r[page]["kernel"])
    C.check(f"{mode}: a debug write reaches the user page", r["user"]["write"] == REPL,
            r["user"]["write"])
    want = OK if mode.endswith("SUM") else L.QEMU_PLUGIN_VADDR_UNMAPPED
    C.check(f"{mode}: the CPU's own access to the user page is "
            + ("allowed" if want == OK else "still refused"),
            r["user"]["cpu"] == want, r["user"]["cpu"])
r = R.get("U")
if r:
    C.check("U: the debug read of the user page sees the marker", r["user"]["debug"] == MARK,
            r["user"]["debug"])
    C.check("U: the debug read of the supervisor page is refused (U-mode's view)",
            r["super"]["debug"] == "refused", r["super"]["debug"])
sys.exit(C.report(f"RISCV_SUM_BARE arch={arch} cases={sorted(k for k in R if k != 'error')}"))
