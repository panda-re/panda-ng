"""Check docs/features.md's nightly CI claims against a guest-suite run's results.

    python3 tools/docs/ci_evidence.py --run <guest.yml run id>   # downloads its artifacts (gh)
    python3 tools/docs/ci_evidence.py <dir>...                    # artifacts already downloaded

tools/docs/gen.py derives where each test runs nightly from the workflows and the tests'
PANDA_TEST metadata. This reads the `results` files a run wrote (tests/run.sh, tests/busybox.sh
and guest.yml's own loops: "PASS|FAIL|TIMEOUT <secs>s <image> <test> [args]") and the logs next to
them, and reports each nightly (test, arch) that has no PASS in the run: not run, failed, or
passed only by skipping itself ("SKIP" or "ok   skipped" in its log). It also lists the runs
that passed on an arch the test does not declare, which its metadata could add. Exits 1 if a
nightly claim has no PASS. Needs Python 3.11 (tomllib, through gen.py).
"""
import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen  # noqa: E402

SKIPPED = re.compile(r"^(?:SKIP\b|ok\s+skipped\b|.*: SKIP\b)", re.M)


def image_arch(image):
    """busybox-powerpc64le -> ppc64le, debian-13-riscv64 -> riscv64"""
    if image.startswith("busybox-"):
        return gen.testmeta.canonical(image[len("busybox-"):])
    return gen.testmeta.canonical(image.rsplit("-", 1)[-1])


def read_results(dirs):
    """{(test path, arch): [(status, detail)]} from every results file under dirs."""
    out = {}
    for d in dirs:
        for res in sorted(Path(d).rglob("results")):
            for line in res.read_text().splitlines():
                f = line.split()
                if len(f) < 4 or f[0] not in ("PASS", "FAIL", "TIMEOUT", "XFAIL"):
                    continue
                status, image, test, args = f[0], f[2], f[3].split("[")[0], " ".join(f[4:])
                log = res.parent / image / f"{test}.log"
                if status == "PASS" and not args and log.exists() and SKIPPED.search(log.read_text(errors="replace")):
                    status = "SKIP"
                out.setdefault((f"tests/{test}.py", image_arch(image)), []).append(
                    (status, f"{image} {test} {args}".strip()))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dirs", nargs="*")
    ap.add_argument("--run", help="a guest.yml run id: download its artifacts with gh")
    opt = ap.parse_args()
    dirs = list(opt.dirs)
    if opt.run:
        d = tempfile.mkdtemp(prefix=f"ci-evidence-{opt.run}-")
        subprocess.run(["gh", "run", "download", opt.run, "-D", d], check=True)
        dirs.append(d)
    if not dirs:
        ap.error("give --run or result directories")
    results = read_results(dirs)
    claims = {(path, a) for path, by_arch in gen.ci_runs().items()
              for a, when in by_arch.items() if a and "nightly" in when}
    tested = {Path(t.split()[0]).as_posix() for f in gen.tomllib.loads(
        (gen.ROOT / "docs/features.toml").read_text())["feature"] for t in f.get("tests", [])}
    bad = []
    for path, a in sorted(claims):
        got = [s for s, _ in results.get((path, a), [])]
        if "PASS" in got:
            continue
        why = ("not run" if not got else "skipped itself" if set(got) == {"SKIP"} else
               "failed (" + ", ".join(sorted(set(got) - {"PASS"})) + ")")
        bad.append(f"{path} on {a}: {why}" + ("" if path in tested else " (no feature lists it)"))
    extra = sorted(f"{path} on {a}" for (path, a), rs in results.items()
                   if any(s == "PASS" for s, _ in rs) and a not in gen.declared(path)
                   and gen.test_meta(path)[1] and gen.declared(path))
    for e in gen.errors:
        print("gen.py:", e, file=sys.stderr)
    print(f"{len(claims)} nightly (test, arch) claims, {len(claims) - len(bad)} with a PASS")
    for b in bad:
        print("  no PASS:", b)
    for e in extra:
        print("  passed, not declared:", e)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
