"""Guest tests on tests/mkbusybox.py images with every variant their PANDA_TEST metadata declares
for the image's arch (smp, intel, thumb, ...), the way tests/run.sh runs tests at their defaults:
images in parallel, each image's items one after another. Items the metadata marks xfail are
listed, not run.

Run: panda-python tests/run_variants.py <dir of busybox-<arch>.json, or one>... --tests "a b"
Environment: PANDA_PYTHON (default: this Python), OUT (default $TMPDIR/panda-variants-<time>),
JOBS (images at once, default 4), TIMEOUT (seconds per item, default 1800).

Output: $OUT/results, one "PASS|FAIL|TIMEOUT|XFAIL <secs>s <image> <test>[<variants>]" line per
item (appended, so tests/run.sh's results can share it); logs in $OUT/<image>/. Exits 1 if any
item that ran did not pass.
"""
import argparse
import concurrent.futures
import glob
import json
import os
import subprocess
import sys
import tempfile
import time

PANDA_TEST = None   # a runner

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from pandatest import meta  # noqa: E402


def image_arch(path):
    """The image's arch as test metadata names it (ppc64le: a little-endian ppc64 guest)"""
    with open(path) as f:
        img = json.load(f)
    if img["arch"] == "ppc64" and "64le" in str(img.get("extra_args")):
        return "ppc64le"
    return img["arch"]


def items(image, tests):
    """[(test, params, args, env, xfail)] for the image"""
    arch = image_arch(image)
    out = []
    for t in tests:
        _, m = meta.read(os.path.join(HERE, f"{t}.py"))
        if m is None or arch not in m.get("arches", []):
            continue
        for a, params in meta.expand(m):
            if a == arch:
                out.append((t, params, meta.variant_args(params), meta.variant_env(params),
                            meta.xfail_for(m, arch, params)))
    return out


def run_image(image, tests, python, out, timeout):
    name = os.path.basename(image)[:-len(".json")]
    os.makedirs(os.path.join(out, name), exist_ok=True)
    lines, ok = [], True
    for t, params, args, env, xfail in items(image, tests):
        label = meta.item_name(t, None, params)
        if xfail:
            lines.append(f"XFAIL 0s {name} {label}: {xfail['reason']}")
            print(lines[-1], flush=True)
            continue
        log = os.path.join(out, name, label.replace("[", "-").replace("]", "").replace(",", "-")
                           .replace("=", "") + ".log")
        work = tempfile.mkdtemp(prefix="rv-", dir=os.environ.get("TMPDIR"))
        start = time.time()
        with open(log, "w") as f:
            try:
                rc = subprocess.run([python, os.path.join(HERE, f"{t}.py"), image] + args,
                                    cwd=work, stdout=f, stderr=subprocess.STDOUT,
                                    env=dict(os.environ, **env), timeout=timeout).returncode
                status = "PASS" if rc == 0 else "FAIL"
            except subprocess.TimeoutExpired:
                status = "TIMEOUT"
        subprocess.run(["rm", "-rf", work])
        ok = ok and status == "PASS"
        lines.append(f"{status} {int(time.time() - start)}s {name} {label}")
        print(lines[-1], flush=True)
    return lines, ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("images", nargs="+")
    ap.add_argument("--tests", required=True, help="space-separated test names")
    opt = ap.parse_args()
    images = []
    for a in opt.images:
        images += sorted(glob.glob(os.path.join(a, "*.json"))) if os.path.isdir(a) else [a]
    images = [os.path.realpath(i) for i in images]
    out = os.path.realpath(os.environ.get("OUT") or os.path.join(
        tempfile.gettempdir(), time.strftime("panda-variants-%Y%m%d-%H%M%S")))
    os.makedirs(out, exist_ok=True)
    python = os.environ.get("PANDA_PYTHON") or sys.executable
    timeout = int(os.environ.get("TIMEOUT", "1800"))
    ok = True
    with concurrent.futures.ThreadPoolExecutor(int(os.environ.get("JOBS", "4"))) as ex:
        futs = [ex.submit(run_image, i, opt.tests.split(), python, out, timeout) for i in images]
        with open(os.path.join(out, "results"), "a") as res:
            for f in futs:
                lines, good = f.result()
                ok = ok and good
                res.writelines(ln + "\n" for ln in lines)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
