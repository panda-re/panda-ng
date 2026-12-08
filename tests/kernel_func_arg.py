"""A Linux kernel function's arguments, read at its entry with the engine's table
(panda_kernel_func_arg) and through pandare2's 'linux_kernel' convention, on every architecture.

Run: panda-python tests/kernel_func_arg.py <dir>/busybox-<arch>.json   (an image from
tests/mkbusybox.py, or an i386 one made the same way; the machine is tests/testmachine.py's)

Checks:
- panda_kernel_func_arg_loc gives each architecture's kernel calling convention: the registers in
  order (x86_64 rdi..r9, i386 eax/edx/ecx, arm r0-r3, aarch64 x0-x7, mips o32 a0-a3, mips64 a0-a7,
  ppc and ppc64 eight GPRs from r3, riscv64 and loongarch64 a0-a7), then the stack offsets at entry (none on
  ppc64), and refuses an argument below 0 or from PANDA_KERNEL_FUNC_ARGS_MAX on;
- a hook at do_fchownat(int dfd, const char *filename, uid_t user, gid_t group, int flag) (its
  address from /proc/kallsyms; ppc64 ELFv2's local entry) sees the five arguments `chown -h` and
  `chown` pass: AT_FDCWD, the path, the ids and AT_SYMLINK_NOFOLLOW or 0. On i386 the last two
  are on the stack and on arm the last one is;
- pandare2's get_arg(cpu, n, 'linux_kernel') is the engine's value, and a register argument is the
  register the location names (get_reg by its name);
- set_arg(cpu, 3, gid, 'linux_kernel') at the hook changes the group the kernel sets (a register,
  or the stack on i386).
"""
import argparse
import sys

from testlib import Checks, progress
from testmachine import Agent, Machine

PANDA_TEST = dict(area="hooks", tier="guest", fixture="testmachine",
                  arches=["x86_64", "i386", "aarch64", "arm", "riscv64", "mipsel", "mips", "mips64el",
                          "mips64", "ppc", "ppc64", "loongarch64"], timeout=600)

ap = argparse.ArgumentParser()
ap.add_argument("image")
opt = ap.parse_args()

m = Machine(opt.image)
panda = m.panda()
arch = m.arch
agent = Agent(panda)
lib, ffi = panda.libpanda, panda.ffi

A8 = [f"a{i}" for i in range(8)]
EXPECT = {   # arch: (register names, the first stack argument's offset, its slot size)
    "x86_64": (["rdi", "rsi", "rdx", "rcx", "r8", "r9"], 8, 8),
    "i386": (["eax", "edx", "ecx"], 4, 4),
    "arm": (["r0", "r1", "r2", "r3"], 0, 4),
    "aarch64": ([f"x{i}" for i in range(8)], 0, 8),
    "mips": (A8[:4], 16, 4), "mipsel": (A8[:4], 16, 4),
    "mips64": (A8, 0, 8), "mips64el": (A8, 0, 8),
    "ppc": ([f"r{i}" for i in range(3, 11)], 8, 4),
    "ppc64": ([f"r{i}" for i in range(3, 11)], None, 8),
    "riscv64": (A8, 0, 8), "loongarch64": (A8, 0, 8),
}

AT_FDCWD = 0xffffff9c          # -100, low 32 bits (an int: the upper half isn't the ABI's)
AT_SYMLINK_NOFOLLOW = 0x100
PATH = "/tmp/kfa"
RUNS = {1234: ("chown -h 1234:5678", 5678, AT_SYMLINK_NOFOLLOW),
        4321: ("chown 4321:8765", 8765, 0)}
SET_UID, SET_GID, NEW_GID = 1111, 2222, 3333

st = {"locs": None, "hits": {}, "errors": [], "set": None}
out = {}


def locs(cpu):
    """(n, kind, name or offset, reg index or size) for n in -1..MAX, None where refused."""
    res = []
    for n in range(-1, lib.PANDA_KERNEL_FUNC_ARGS_MAX + 1):
        loc = ffi.new("panda_arg_loc *")
        if not lib.panda_kernel_func_arg_loc(cpu, n, loc):
            res.append((n, None))
        elif loc.kind == lib.PANDA_ARG_IN_REG:
            res.append((n, ("reg", ffi.string(loc.name).decode(), loc.reg, loc.size)))
        else:
            res.append((n, ("stack", loc.sp_offset, loc.size)))
    return res


def on_entry(cpu, tb, h):
    try:
        if st["locs"] is None:
            st["locs"] = locs(cpu)
        vals = []
        for n in range(5):
            v = ffi.new("uint64_t *")
            vals.append(v[0] if lib.panda_kernel_func_arg(cpu, n, v) else None)
        uid = None if vals[2] is None else vals[2] & 0xffffffff
        if uid not in RUNS and uid != SET_UID:
            return
        py = [panda.arch.get_arg(cpu, n, convention="linux_kernel") for n in range(5)]
        regs = []
        for n in range(5):
            loc = panda.arch.kernel_func_arg_loc(cpu, n)
            if loc[0] == "reg":
                regs.append((n, loc[1], panda.arch.get_reg(cpu, loc[1]), vals[n]))
        try:
            path = panda.read_str(cpu, vals[1])
        except ValueError:
            path = None
        st["hits"].setdefault(uid, []).append({"vals": vals, "py": py, "regs": regs, "path": path})
        if uid == SET_UID:
            panda.arch.set_arg(cpu, 3, NEW_GID, convention="linux_kernel")
            st["set"] = panda.arch.get_arg(cpu, 3, convention="linux_kernel")
    except Exception as e:  # noqa: BLE001 - reported as a check
        st["errors"].append(repr(e))


def entry_address():
    rc, o = agent.run("grep -E ' [tT] \\.?do_fchownat$' /proc/kallsyms")
    words = o.decode(errors="replace").split()
    if rc != 0 or not words:
        return None
    addr = int(words[0], 16)
    out["kallsyms"] = " ".join(words[:3])
    return addr


@panda.queue_blocking
def drive():
    try:
        m.revert(panda, agent)
        addr = entry_address()
        out["addr"] = addr
        if addr is None:
            return
        if arch == "ppc64":
            # ELFv2: a function that sets up r2 (addis r2,r12; addi r2,r2) is entered past them
            cpu = panda.get_cpu()
            word = panda.virtual_memory_read(cpu, addr, 4)
            for order in ("big", "little"):
                if int.from_bytes(word, order) >> 16 == 0x3c4c:
                    addr += 8
                    out["local_entry"] = True
        panda.hook(addr, kernel=True)(on_entry)
        agent.run(f"rm -f {PATH}; touch {PATH}")
        for uid, (cmd, _, _) in RUNS.items():
            rc, o = agent.run(f"{cmd} {PATH}")
            out[cmd] = (rc, o.decode(errors="replace"))
        agent.run(f"chown {SET_UID}:{SET_GID} {PATH}")
        rc, o = agent.run(f"ls -ln {PATH}")
        out["ls"] = o.decode(errors="replace").split()
    except Exception as e:  # noqa: BLE001
        out["error"] = repr(e)
    finally:
        panda.end_analysis()


panda.run()

C = Checks(arch)
progress(f"{arch}: {out.get('kallsyms')} hook at {out.get('addr') and hex(out['addr'])}"
         f"{' (local entry)' if out.get('local_entry') else ''}; hits {sorted(st['hits'])}")
C.check("the run finished without an error", "error" not in out and not st["errors"],
        out.get("error") or st["errors"][:3])
C.check("do_fchownat found in /proc/kallsyms", out.get("addr") is not None)

regs, off, size = EXPECT[arch]
want = [(-1, None)]
for n in range(lib.PANDA_KERNEL_FUNC_ARGS_MAX):
    if n < len(regs):
        want.append((n, ("reg", regs[n], None, size)))
    elif off is None:
        want.append((n, None))
    else:
        want.append((n, ("stack", off + size * (n - len(regs)), size)))
want.append((lib.PANDA_KERNEL_FUNC_ARGS_MAX, None))
got = st["locs"] or []
# the register index is checked against pandare2's get_reg below; the name and size here
norm = [(n, None if l is None else (l[0], l[1], None, l[3]) if l[0] == "reg" else l) for n, l in got]
C.check("panda_kernel_func_arg_loc is the architecture's kernel convention", norm == want,
        [(a, b) for a, b in zip(norm, want) if a != b][:4] or (len(norm), len(want)))

for uid, (cmd, gid, flag) in RUNS.items():
    hits = st["hits"].get(uid, [])
    C.check(f"`{cmd}` reached do_fchownat", len(hits) >= 1, out.get(cmd))
    if not hits:
        continue
    h = hits[0]
    v = h["vals"]
    got5 = [None if x is None else x & 0xffffffff for x in v]
    C.check(f"`{cmd}`: dfd, uid, gid, flag are AT_FDCWD, {uid}, {gid}, {flag:#x}",
            got5[0] == AT_FDCWD and got5[2] == uid and got5[3] == gid and got5[4] == flag,
            [None if x is None else hex(x) for x in v])
    C.check(f"`{cmd}`: filename points at {PATH}", h["path"] == PATH, h["path"])
    C.check(f"`{cmd}`: pandare2's linux_kernel get_arg is the engine's", h["py"] == v, (h["py"], v))
    C.check(f"`{cmd}`: each register argument is its register",
            all(r == val for _, _, r, val in h["regs"]) and len(h["regs"]) == min(5, len(regs)),
            h["regs"])

ls = out.get("ls", [])
C.check("set_arg(3, linux_kernel) changed the group the kernel set",
        st["set"] == NEW_GID and len(ls) > 3 and ls[2] == str(SET_UID) and ls[3] == str(NEW_GID),
        (st["set"], ls[:4]))
sys.exit(C.report(f"kernel_func_arg {arch}"))
