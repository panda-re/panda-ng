"""Litmus test of the per-vCPU block gates under ThreadSanitizer, on host threads (no guest).

Run: python3 tests/static/cb_gates_litmus.py [ENGINE_OVERLAY_SRC]   (default: <repo>/engine/src)

A vCPU's gate byte (CPUState.plugin_tb_gates) has two writers: the vCPU itself, when its process
filter mask changes, and any thread that changes a block callback (register, enable, disable,
filter). Copies the gate code out of panda/src/panda_qemu_plugin_helpers.c, unchanged, builds
tests/static/cb_gates_litmus.c with -fsanitize=thread, and races the two writers round after round;
fails if a vCPU's byte disagrees with its final mask and the final callbacks after a round, or on
any ThreadSanitizer report. Run it on an aarch64 host as well as x86_64.
Uses CC (default cc), which must support -fsanitize=thread.
"""
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PANDA_TEST = dict(area="callbacks", tier="static", needs=["cc"], args=["{repo}/engine/src"],
                  timeout=600)

HERE = Path(__file__).resolve().parent
SRC = Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parents[1] / "engine" / "src").resolve()
HELPERS = SRC / "panda" / "src" / "panda_qemu_plugin_helpers.c"

TOKENS = re.compile(r'/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[{}]', re.S)

# VCPUS ROUNDS SEED
CONFIGS = [("1 vCPU", "1 20000 1"), ("4 vCPUs", "4 20000 2"), ("8 vCPUs", "8 10000 3")]


def section(text, start, end_fn):
    """From the line matching @start through the end of the definition of function @end_fn."""
    s = re.search(start, text, re.M)
    m = re.search(r'^[A-Za-z_][\w \t*]*?\b' + re.escape(end_fn) + r'\s*\([^;{}]*\)\s*\{',
                  text[s.start():], re.M) if s else None
    if m is None:
        raise AssertionError(f"not found in {HELPERS.name}: {start} .. {end_fn}")
    depth = 0
    for t in TOKENS.finditer(text, s.start() + m.end() - 1):
        if t.group() == '{':
            depth += 1
        elif t.group() == '}':
            depth -= 1
            if depth == 0:
                line = text.count('\n', 0, s.start()) + 1
                return f'#line {line} "{HELPERS}"\n' + text[s.start():t.end()] + '\n'
    raise AssertionError(f"unclosed function body: {end_fn}")


def main():
    cc = shlex.split(os.environ.get("CC", "cc"))
    failed = []
    with tempfile.TemporaryDirectory(prefix="cb-gates-litmus.") as d:
        d = Path(d)
        (d / "gates_extracted.h").write_text(
            section(HELPERS.read_text(), r"^static uint8_t gate_all;", "panda_block_gates_update"))
        exe = d / "cb_gates_litmus"
        r = subprocess.run(cc + ["-std=gnu11", "-O1", "-g", "-fsanitize=thread", "-Wall",
                                 "-Wno-unused-function", "-I", str(d),
                                 str(HERE / "cb_gates_litmus.c"), "-o", str(exe), "-lpthread"],
                           capture_output=True, text=True)
        if r.returncode:
            print(r.stdout + r.stderr)
            print("FAIL: build")
            return 1
        env = dict(os.environ, TSAN_OPTIONS="halt_on_error=0 exitcode=66")
        # Without ASLR: ThreadSanitizer refuses some aarch64 kernels' randomized layouts.
        pre = ["setarch", platform.machine(), "-R"] if shutil.which("setarch") else []
        for name, argv in CONFIGS:
            r = subprocess.run(pre + [str(exe)] + argv.split(), capture_output=True, text=True,
                               env=env, timeout=300)
            reports = r.stderr.count("WARNING: ThreadSanitizer")
            ok = r.returncode == 0 and reports == 0
            print(f"{'ok  ' if ok else 'FAIL'} {name}: {r.stdout.strip()}"
                  f" (exit {r.returncode}, {reports} ThreadSanitizer reports)")
            if not ok:
                print(r.stderr[-6000:])
                failed.append(name)
    print(f"{len(CONFIGS) - len(failed)}/{len(CONFIGS)} configurations passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
