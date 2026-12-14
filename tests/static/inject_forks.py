"""The engine's own refusal of injected calls (engine/src/panda/src/inject-forks.h).

Run: python3 tests/static/inject_forks.py   (needs a C compiler: cc, or $CC)

Compiles inj_call_refused() alone and asks it about every system call of every injector ABI in
the number table (python/core/pandare2/inject_numbers.py, generated from syscalls2's prototype
tables). Checks that it refuses exactly fork, vfork, clone and clone3 (and MIPS o32's indirect
syscall) with EFORK, and exit, exit_group, execve, execveat, sigreturn and rt_sigreturn with
ENORETURN, by number, for each ABI, so that a C caller of panda_inject_submit() can't make one
either. Then the encodings the kernel decodes to the same call: upper bits above the 32 the
kernel keeps, x86_64's x32 bit, and on 64-bit MIPS the o32 and n32 ranges.

Also inj_call_replace(), next()'s PANDA_INJECT_REPLACE: it allows exactly exit, exit_group,
execve and execveat (as INJ_K_EXIT, INJ_K_EXIT_GROUP, INJ_K_EXEC), keeps refusing sigreturn and
rt_sigreturn (ENORETURN) and fork-like calls (EFORK), and refuses every call that returns
(EINVAL).
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

PANDA_TEST = dict(area="inject", tier="static", nix_check="inject-forks")

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("inject_numbers",
                                              ROOT / "python/core/pandare2/inject_numbers.py")
nums = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nums)

EINVAL, EFORK, ENORETURN = -7, -11, -12
K_EXIT, K_EXIT_GROUP, K_EXEC = 2, 4, 8
REPLACE = {"exit": K_EXIT, "exit_group": K_EXIT_GROUP, "execve": K_EXEC, "execveat": K_EXEC}
FORKS = {"fork", "vfork", "clone", "clone3"}
NORETURN = {"exit", "exit_group", "execve", "execveat", "sigreturn", "rt_sigreturn"}


def want(abi, name):
    if name in FORKS or (abi == "mips_o32" and name == "syscall"):
        return EFORK
    return ENORETURN if name in NORETURN else 0


def want_replace(abi, name):
    w = want(abi, name)
    if w == EFORK:
        return EFORK
    return REPLACE.get(name, ENORETURN if name in NORETURN else EINVAL)


# (abi, what, number, status): numbers the kernel decodes as a refused call
I = {a: i for i, a in enumerate(nums.ABIS)}
ENCODED = [
    ("x86_64", "clone + 2^32", 56 + 2**32, EFORK),
    ("x86_64", "x32 clone", 0x40000000 + 56, EFORK),
    ("x86_64", "x32 clone3", 0x40000000 + 435, EFORK),
    ("x86_64", "x32 execve", 0x40000000 + 520, ENORETURN),
    ("x86_64", "x32 clone + 2^32", 2**32 + 0x40000000 + 56, EFORK),
    ("i386", "fork + 2^32", 2 + 2**32, EFORK),
    ("aarch64", "clone + 2^32", 220 + 2**32, EFORK),
    ("aarch64", "-1 << 32 | clone3", (-1 << 32) | 435, EFORK),
    ("arm", "clone + 2^32", 120 + 2**32, EFORK),
    ("ppc", "fork + 2^32", 2 + 2**32, EFORK),
    ("ppc64", "clone + 2^32", 120 + 2**32, EFORK),
    ("riscv64", "clone + 2^32", 220 + 2**32, EFORK),
    ("loongarch64", "clone3 + 2^32", 435 + 2**32, EFORK),
    ("mips_o32", "syscall (indirect)", 4000, EFORK),
    ("mips_o32", "clone + 2^32", 4120 + 2**32, EFORK),
    ("mips_n64", "o32 fork", 4002, EFORK),
    ("mips_n64", "o32 clone", 4120, EFORK),
    ("mips_n64", "o32 clone3", 4435, EFORK),
    ("mips_n64", "o32 syscall", 4000, EFORK),
    ("mips_n64", "o32 execve", 4011, ENORETURN),
    ("mips_n64", "n32 clone", 6055, EFORK),
    ("mips_n64", "n32 fork", 6056, EFORK),
    ("mips_n64", "n32 clone3", 6435, EFORK),
    ("mips_n64", "n32 exit_group", 6205, ENORETURN),
    ("mips_n64", "n64 clone + 2^32", 5055 + 2**32, EFORK),
]
PROGRAM = r'''
#include <stdio.h>
#include "inject-forks.h"
int main(void)
{
    int abi;
    long long nr;
    while (scanf("%d %lld", &abi, &nr) == 2) {
        printf("%d %d\n", inj_call_refused(abi, nr), inj_call_replace(abi, nr));
    }
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix="inject-forks-") as tmp:
    src, exe = Path(tmp) / "t.c", Path(tmp) / "t"
    src.write_text(PROGRAM)
    subprocess.run([os.environ.get("CC", "cc"), "-std=c11", "-Wall", "-Werror",
                    "-I", str(ROOT / "engine/src/include"),
                    "-I", str(ROOT / "engine/src/panda/src"), str(src), "-o", str(exe)], check=True)
    cases = []
    for i, abi in enumerate(nums.ABIS):
        for name, (nr, _) in nums.NUMBERS[abi].items():
            cases.append((abi, i, name, nr, want(abi, name), want_replace(abi, name)))
        cases.append((abi, i, "(no such number)", 99999, 0, EINVAL))
    for abi, what, nr, w in ENCODED:
        nr = (nr + 2**63) % 2**64 - 2**63          # as an int64_t
        wr = EFORK if w == EFORK else REPLACE.get(what.split()[-1], ENORETURN)
        cases.append((abi, I[abi], what, nr, w, wr))
    words = subprocess.run([str(exe)], input="".join(f"{c[1]} {c[3]}\n" for c in cases),
                           capture_output=True, text=True, check=True).stdout.split()
    out, rout = words[0::2], words[1::2]

bad = [f"{abi} {name} ({nr:#x}): {r}, want {w}"
       for (abi, _, name, nr, w, _), r in zip(cases, out) if int(r) != w]
bad += [f"{abi} {name} ({nr:#x}) replace: {r}, want {w}"
        for (abi, _, name, nr, _, w), r in zip(cases, rout) if int(r) != w]
seen = {(c[0], int(r)) for c, r in zip(cases, out) if int(r)}
seen |= {(c[0], int(r)) for c, r in zip(cases, rout)}
missing = [(a, w) for a in nums.ABIS for w in (EFORK, ENORETURN, K_EXIT, K_EXIT_GROUP, K_EXEC)
           if (a, w) not in seen]
if len(out) != len(cases) or len(rout) != len(cases) or bad or missing:
    print("FAIL: inj_call_refused/inj_call_replace:",
          "; ".join(bad[:10]) or f"never seen: {missing}", file=sys.stderr)
    sys.exit(1)
print(f"PASS: inj_call_refused refuses exactly the fork-like and non-returning calls, and "
      f"inj_call_replace allows exactly exit, exit_group, execve and execveat, on all "
      f"{len(nums.ABIS)} ABIs, and their other encodings ({len(cases)} numbers)")
