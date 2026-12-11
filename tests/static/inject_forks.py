"""The engine's own refusal of fork-like injected calls (engine/src/panda/src/inject-forks.h).

Run: python3 tests/static/inject_forks.py   (needs a C compiler: cc, or $CC)

Compiles inj_call_forks() alone and asks it about every system call of every injector ABI in
the number table (python/core/pandare2/inject_numbers.py, generated from syscalls2's prototype
tables). Checks that it refuses exactly fork, vfork, clone and clone3, by number, for each ABI,
so that a C caller of panda_inject_submit() can't make one either.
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

FORKS = {"fork", "vfork", "clone", "clone3"}
PROGRAM = r'''
#include <stdio.h>
#include "inject-forks.h"
int main(void)
{
    int abi;
    long long nr;
    while (scanf("%d %lld", &abi, &nr) == 2) {
        printf("%d\n", inj_call_forks(abi, nr));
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
            cases.append((abi, i, name, nr))
        cases.append((abi, i, "(no such number)", 99999))
    out = subprocess.run([str(exe)], input="".join(f"{i} {nr}\n" for _, i, _, nr in cases),
                         capture_output=True, text=True, check=True).stdout.split()

bad = [f"{abi} {name} ({nr}): {'refused' if r == '1' else 'allowed'}"
       for (abi, _, name, nr), r in zip(cases, out) if (r == "1") != (name in FORKS)]
seen = {abi for (abi, _, name, _), r in zip(cases, out) if r == "1"}
if len(out) != len(cases) or bad or seen != set(nums.ABIS):
    print("FAIL: inj_call_forks:", "; ".join(bad[:10]) or f"ABIs refusing nothing: "
          f"{sorted(set(nums.ABIS) - seen)}", file=sys.stderr)
    sys.exit(1)
print(f"PASS: inj_call_forks refuses exactly fork, vfork, clone and clone3 on all {len(nums.ABIS)} "
      f"ABIs ({len(cases)} numbers)")
