"""Litmus test of the pending-call store under ThreadSanitizer, on host threads (no guest).

Run: python3 tests/static/sc_litmus.py [ENGINE_OVERLAY_SRC]   (default: <repo>/engine/src)

Copies sc_claim, sc_prune, sc_renumber, sc_find, sc_take, sc_child, sc_watch_add/del, sc_pinned
and the store's types out of panda/src/syscall-pair.c and syscall-pair-int.h (unchanged;
tests/static/unit/extract.py), builds tests/static/unit/sc_litmus.c with -fsanitize=thread, and
runs it in configurations that stress eviction (one set of four ways), child copies against
owners, and the common case. Fails on a broken invariant (sc_litmus.c lists them) or a
ThreadSanitizer report that is not listed in tests/static/unit/sc_litmus.supp. Each suppression
there is a read that the protocol validates afterwards (by the CAS that claims the way, or by the
key check under BUSY); a new report, or a report whose suppression is removed, fails.

The one-set configurations run in several short processes: ThreadSanitizer keeps a bounded
history of each thread, and a report whose older access has left it has no stack there
("failed to restore the stack"), so no suppression can match it.

Runs without address-space randomization (setarch -R). Run it on an aarch64 host as well as x86_64: the protocol's acquire/release pairs only matter
where the hardware reorders. Uses CC (default cc), which must support -fsanitize=thread.
"""
import os
import platform
import shutil
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

PANDA_TEST = dict(area="syscalls", tier="static", needs=["cc"], args=["{repo}/engine/src"],
                  timeout=900)

HERE = Path(__file__).resolve().parent / "unit"
sys.path.insert(0, str(HERE))
from extract import extract  # noqa: E402

SRC = Path(sys.argv[1] if len(sys.argv) > 1 and __name__ == "__main__" else HERE.parents[2] / "engine" / "src").resolve()
PAIR = SRC / "panda" / "src" / "syscall-pair.c"
INT = SRC / "panda" / "src" / "syscall-pair-int.h"

# THREADS KEYS ITERS SETS_LOG CHILD_THREADS, and the processes to run
CONFIGS = [
    ("eviction: 4 vCPUs, 3 keys each, 1 set", "4 3 3000 0 0", 10),
    ("eviction and children: 4 vCPUs, 2 keys, 1 set, 2 child threads", "4 2 3000 0 2", 7),
    ("children: 4 vCPUs, 4 keys, 16 sets, 2 child threads", "4 4 20000 4 2", 1),
    ("common case: 8 vCPUs, 8 keys, 2048 sets", "8 8 10000 11 0", 1),
]


def main(supp=HERE / "sc_litmus.supp"):
    cc = shlex.split(os.environ.get("CC", "cc"))
    failed = []
    with tempfile.TemporaryDirectory(prefix="sc-litmus.") as d:
        d = Path(d)
        (d / "sc_int.h").write_text(extract(INT, [("range", r"^#define SC_SETS_LOG",
                                                   r"^/\* A delivery: to the number's route")]))
        (d / "sc_pair.h").write_text(extract(PAIR, [
            ("range", r"^#define SC_CLAIM", r"^$"),
            "fn:sc_watch_add", "fn:sc_watch_del", "fn:sc_pinned", "fn:sc_prune", "fn:sc_renumber",
            "fn:sc_claim", "fn:sc_where", "fn:sc_find", "fn:sc_take", "fn:sc_child_slot", "fn:sc_child"]))
        exe = d / "sc_litmus"
        build = cc + ["-std=gnu11", "-O1", "-g", "-fsanitize=thread", "-Wall", "-Wno-unused-function",
                      "-I", str(d), "-I", str(HERE), "-I", str(SRC / "include"),
                      str(HERE / "sc_litmus.c"), "-o", str(exe), "-lpthread"]
        r = subprocess.run(build, capture_output=True, text=True)
        if r.returncode:
            print(r.stdout + r.stderr)
            print("FAIL: build")
            return 1
        env = dict(os.environ, TSAN_OPTIONS="halt_on_error=0 exitcode=66 history_size=7 "
                   f"suppressions={supp} print_suppressions=0")
        # Without ASLR: ThreadSanitizer refuses some aarch64 kernels' randomized layouts
        # ("unexpected memory mapping").
        pre = ["setarch", platform.machine(), "-R"] if shutil.which("setarch") else []
        for name, argv, rounds in CONFIGS:
            for n in range(rounds):
                r = subprocess.run(pre + [str(exe)] + argv.split(), capture_output=True, text=True,
                                   env=env, timeout=600)
                reports = r.stderr.count("WARNING: ThreadSanitizer")
                ok = r.returncode == 0 and reports == 0
                if not ok:
                    break
            print(f"{'ok  ' if ok else 'FAIL'} {name}: {r.stdout.strip()}"
                  f" (round {n + 1} of {rounds}, exit {r.returncode}, {reports} unsuppressed ThreadSanitizer reports)")
            if not ok:
                print(r.stderr[-6000:])
                failed.append(name)
    print(f"{len(CONFIGS) - len(failed)}/{len(CONFIGS)} configurations passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
