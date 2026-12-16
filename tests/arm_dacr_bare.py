"""Debug reads and writes through short-descriptor tables whose domain is "no access", bare metal.

Run: panda-python tests/arm_dacr_bare.py

Kernels built with CONFIG_CPU_SW_DOMAIN_PAN keep the ARM user domain "no access" in DACR while
they run, and open it only inside their uaccess routines; a debug access, which checks no access
permissions, must still translate a user address then (tests/arm_dacr_read.py does it on a
kernel). This test builds the case without an OS: on the virt board's Cortex-A15, at the first
block, it writes translation tables into RAM (a 1 MB section and a 4 KB page of a coarse table,
both in domain 1, AP full access), points TTBR0 at them with TTBCR 0, turns the MMU on and sets
DACR (domain 0 client, domain 1 as each case says), all from the callback, and puts the CPU back
before it returns. For the ARMv6 walk (SCTLR.XP set) and the ARMv5 one (XP clear), checks:
- with domain 1 client, the debug reads see the marker (the tables are right);
- with domain 1 "no access" and with the reserved value, the debug reads (panda.virtual_memory_read)
  see it too, and a debug write (panda.virtual_memory_write) reaches the physical page;
- the CPU's own access still takes the domain fault: a plugin read in the current mode
  (QEMU_PLUGIN_VADDR_CURRENT, no fault raised) is refused;
- the user-access read (panda.guest.read_virt_user), which opens no-access domains as the kernel's
  uaccess routines do, sees the marker and leaves DACR as it was.
"""
import sys

from testlib import Checks

from pandare2 import Panda

PANDA_TEST = dict(area="mem", tier="guest", fixture="none", arches=["arm"], timeout=300)

RAM = 0x40000000
L1 = RAM + 0x4000            # 16 KB aligned first-level table
L2 = RAM + 0x8000            # a coarse second-level table
SECTION_PA = RAM + 0x100000  # 1 MB aligned
PAGE_PA = RAM + 0x200000
SECTION_VA = 0x80000000
PAGE_VA = 0x80100000
DOMAIN = 1
SCTLR_M, SCTLR_XP = 1 << 0, 1 << 23
MARK = b"short-descriptor-domain-marker!!"
REPL = b"SHORT-DESCRIPTOR-DEBUG-WRITE!!!!"

panda = Panda(arch="arm", mem="64M",
              extra_args=["-M", "virt", "-cpu", "cortex-a15", "-display", "none"])
ffi, L = panda.ffi, panda.libpanda
C = Checks("arm")
R = {}


def put(table, offset, desc):
    table[offset:offset + 4] = desc.to_bytes(4, "little")


def tables(v6):
    l1 = bytearray(16384)
    sec = SECTION_PA | (3 << 10) | (DOMAIN << 5) | 0b10
    put(l1, (SECTION_VA >> 20) * 4, sec)
    put(l1, (PAGE_VA >> 20) * 4, L2 | (DOMAIN << 5) | 0b01)
    l2 = bytearray(1024)
    # ARMv6 extended small page: AP[1:0] = 3, APX 0; ARMv5 small page: AP3..AP0 = 3
    put(l2, ((PAGE_VA >> 12) & 0xff) * 4, PAGE_PA | (0x030 if v6 else 0xff0) | 0b10)
    panda.physical_memory_write(L1, bytes(l1))
    panda.physical_memory_write(L2, bytes(l2))


def debug_read(cpu, va):
    try:
        return bytes(panda.virtual_memory_read(cpu, va, len(MARK)))
    except ValueError as e:
        return repr(e)


def plugin_read(va):
    b = L.g_byte_array_new()
    try:
        r = L.qemu_plugin_read_memory_vaddr_fault(va, b, len(MARK), L.QEMU_PLUGIN_VADDR_CURRENT,
                                                  False)
        return r
    finally:
        L.g_byte_array_free(b, True)


def user_read(cpu, va):
    try:
        return panda.guest.read_virt_user(cpu, va, len(MARK))
    except Exception as e:  # noqa: BLE001 - GuestWriteFault, reported
        return repr(e)


def case(cpu, env, walk, dacr_field):
    """One DACR value for domain 1 under one walk: what each reader sees."""
    env.cp15.dacr_ns = 0x1 | (dacr_field << (2 * DOMAIN))
    panda.guest.env_sync(cpu)
    out = {}
    for name, va, pa in (("section", SECTION_VA, SECTION_PA), ("page", PAGE_VA, PAGE_PA)):
        panda.physical_memory_write(pa, MARK)
        out[name] = dict(debug=debug_read(cpu, va), cur=plugin_read(va))
        before = env.cp15.dacr_ns
        out[name]["user"] = user_read(cpu, va)
        out[name]["dacr_kept"] = env.cp15.dacr_ns == before
        if dacr_field != 1:
            try:
                panda.virtual_memory_write(cpu, va, REPL)
                out[name]["write"] = bytes(panda.physical_memory_read(pa, len(REPL)))
            except ValueError as e:
                out[name]["write"] = repr(e)
    R[(walk, dacr_field)] = out


@panda.cb_before_block_exec
def first(cpu, tb):
    if R:
        return
    env = panda.cpu_env(cpu)
    saved = (env.cp15.sctlr_ns, env.cp15.ttbr0_ns, env.cp15.tcr_el[1], env.cp15.dacr_ns)
    try:
        for walk, xp in (("v6", SCTLR_XP), ("v5", 0)):
            tables(walk == "v6")
            env.cp15.ttbr0_ns = L1
            env.cp15.tcr_el[1] = 0
            env.cp15.sctlr_ns = (saved[0] & ~SCTLR_XP) | xp | SCTLR_M
            for field in (1, 0, 2):            # client, no access, reserved
                case(cpu, env, walk, field)
    except Exception as e:  # noqa: BLE001 - reported as a check
        R["error"] = repr(e)
    finally:
        env.cp15.sctlr_ns, env.cp15.ttbr0_ns, env.cp15.tcr_el[1], env.cp15.dacr_ns = saved
        panda.guest.env_sync(cpu)
        panda.end_analysis()


panda.run()

C.check("the callback ran every case", "error" not in R and len(R) == 6, R.get("error", len(R)))
for walk in ("v6", "v5"):
    ok = R.get((walk, 1), {})
    C.check(f"{walk}: with domain {DOMAIN} client, debug reads see the marker",
            ok and all(ok[k]["debug"] == MARK for k in ok), ok)
    for field, what in ((0, "no access"), (2, "reserved")):
        r = R.get((walk, field), {})
        C.check(f"{walk}: domain {DOMAIN} {what}: debug reads see the marker (section, page)",
                r and all(r[k]["debug"] == MARK for k in r),
                {k: r[k]["debug"] for k in r})
        C.check(f"{walk}: domain {DOMAIN} {what}: a debug write reaches the page",
                r and all(r[k]["write"] == REPL for k in r), {k: r[k]["write"] for k in r})
        C.check(f"{walk}: domain {DOMAIN} {what}: the CPU's own access still faults",
                r and all(r[k]["cur"] == L.QEMU_PLUGIN_VADDR_UNMAPPED for k in r),
                {k: r[k]["cur"] for k in r})
    r = R.get((walk, 0), {})
    C.check(f"{walk}: domain {DOMAIN} no access: the user-access read sees the marker and leaves "
            "DACR as it was", r and all(r[k]["user"] == MARK and r[k]["dacr_kept"] for k in r),
            {k: (r[k]["user"], r[k]["dacr_kept"]) for k in r})
sys.exit(C.report("ARM_DACR_BARE"))
