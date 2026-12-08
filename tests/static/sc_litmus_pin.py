"""The dlv pin of the pending-call store under ThreadSanitizer (expected to fail today).

Run: python3 tests/static/sc_litmus_pin.py [ENGINE_OVERLAY_SRC]

sc_litmus.py's eviction configurations, without the suppression for the read of an evicted
record (unit/sc_litmus.supp, race:evicted_ok). An entry delivery writes the consumer's data in a
record already published without BUSY; only the vCPU's dlv pin keeps another vCPU from evicting
that record meanwhile. dlv is written with qatomic_set and read with qatomic_read (relaxed), so
nothing orders the delivery's writes before the eviction's writes: ThreadSanitizer reports the
pair. Passes once dlv is stored with release and read with acquire (or the pin is otherwise
ordered).
"""
import sys
from pathlib import Path

PANDA_TEST = dict(area="syscalls", tier="static", needs=["cc"], args=["{repo}/engine/src"],
                  timeout=900,
                  xfail=[dict(when=dict(), reason="the dlv pin is a relaxed store and load: no "
                              "order between an entry delivery's writes and an eviction")])

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sc_litmus  # noqa: E402

SUPP = Path(sc_litmus.HERE) / "sc_litmus.supp"

if __name__ == "__main__":
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".supp") as f:
        f.write("".join(ln for ln in SUPP.read_text().splitlines(True) if "evicted_ok" not in ln))
        f.flush()
        # ThreadSanitizer sees the pair only when both accesses are in its history: up to 8
        # rounds, stopping at the first that reports (one round reported on x86_64 every time,
        # one in three on a 4-core aarch64 host).
        for i in range(8):
            if sc_litmus.main(f.name, [("eviction: 4 vCPUs, 3 keys each, 1 set", "4 3 50000 0 0"),
                                       ("eviction: 4 vCPUs, 2 keys each, 1 set", "4 2 50000 0 0")]):
                sys.exit(1)
        sys.exit(0)
