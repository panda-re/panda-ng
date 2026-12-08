"""Event instances against unsubscribe.

Run: python3 tests/static/events_instances.py [ENGINE_OVERLAY_SRC]   (default: <repo>/engine/src)

Copies panda_subscribe, panda_unsubscribe, panda_sub_set_data_size, panda_event_emit, _open,
_close, _drop and their helpers out of panda/src/events.c (unchanged; unit/extract.py), builds
unit/events_stress.c with a small RCU of its own, once with -fsanitize=address and once with
-fsanitize=thread, and runs each:
  - window: an unsubscribe between panda_event_open's check of the subscription's `live` and its
    reference (the test waits for it in qatomic_inc, which events.c uses only there). The
    unsubscribe drops the last reference and queues the free; open must not take a reference
    then (else after a grace period the instance's close reads freed memory and its drop
    queues the same rcu_head a second time);
  - stress: vCPU threads opening, emitting and closing (an instance held across read
    sections, as from a call's entry to its return) while another thread subscribes and
    unsubscribes.
Passes when both run clean under both sanitizers. Uses CC (default cc) and glib-2.0 (pkg-config).
"""
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

PANDA_TEST = dict(area="events", tier="static", needs=["cc", "glib"], args=["{repo}/engine/src"],
                  timeout=900)

HERE = Path(__file__).resolve().parent / "unit"
sys.path.insert(0, str(HERE))
from extract import extract  # noqa: E402

SRC = Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parents[2] / "engine" / "src").resolve()
EVENTS = SRC / "panda" / "src" / "events.c"

RUNS = [("window", ["window"]), ("stress", ["stress", "4", "20000"])]
SANITIZERS = [("address", dict(ASAN_OPTIONS="detect_leaks=0:halt_on_error=1")),
              ("thread", dict(TSAN_OPTIONS="halt_on_error=1"))]


def main():
    cc = shlex.split(os.environ.get("CC", "cc"))
    glib = subprocess.run(["pkg-config", "--cflags", "--libs", "glib-2.0"], capture_output=True,
                          text=True, check=True).stdout.split()
    failed = []
    with tempfile.TemporaryDirectory(prefix="events-instances.") as d:
        d = Path(d)
        (d / "ev_types.h").write_text(extract(EVENTS, [
            ("range", r"^typedef struct PandaEvent PandaEvent;", r"^static QemuMutex events_lock;")]))
        (d / "ev_fns.h").write_text(extract(EVENTS, [
            "fn:sub_phase", "fn:sub_order", "fn:panda_events_call_rcu", "fn:event_array_free",
            "fn:event_publish", "fn:sub_free", "fn:sub_free_rcu", "fn:sub_unref", "fn:sub_ref_live",
            "fn:panda_event_emit", "fn:panda_event_open", "fn:panda_event_drop",
            "fn:panda_event_close", "fn:panda_subscribe", "fn:panda_sub_set_data_size",
            "fn:sub_remove", "fn:panda_unsubscribe"]))
        for san, opts in SANITIZERS:
            exe = d / f"events_stress_{san}"
            build = cc + ["-std=gnu11", "-O1", "-g", f"-fsanitize={san}", "-fno-omit-frame-pointer",
                          "-Wall", "-Wno-unused-function", "-I", str(d), "-I", str(HERE),
                          "-I", str(SRC / "include"), str(HERE / "events_stress.c"), "-o", str(exe),
                          "-lpthread"] + glib
            r = subprocess.run(build, capture_output=True, text=True)
            if r.returncode:
                print(r.stdout + r.stderr)
                print(f"FAIL: build ({san})")
                return 1
            env = dict(os.environ, **opts)
            for name, argv in RUNS:
                # setarch -R: ThreadSanitizer needs a memory layout without randomization on
                # some hosts (aarch64)
                r = subprocess.run(["setarch", "-R", str(exe)] + argv, capture_output=True,
                                   text=True, env=env, timeout=600)
                reports = [ln for ln in r.stderr.splitlines()
                           if "ERROR: AddressSanitizer" in ln or "WARNING: ThreadSanitizer" in ln]
                ok = r.returncode == 0 and not reports
                print(f"{'ok  ' if ok else 'FAIL'} {san} {name}: {r.stdout.strip()} "
                      f"(exit {r.returncode})")
                if not ok:
                    print(r.stderr[-5000:])
                    failed.append(f"{san} {name}")
    n = len(RUNS) * len(SANITIZERS)
    print(f"{n - len(failed)}/{n} runs passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
