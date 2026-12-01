"""Per-process coverage with two vCPUs: the process filter is per vCPU, so it is exact while other
processes run on the other vCPU.

Run: panda-python tests/blockcov_smp.py <dir>/busybox-<arch>.json <outdir> [--runs N]

On a busybox test machine with --smp 2 and osi_isf (the kernel's ISF next to it), records only
fastcov (tests/programs/fastcov_<arch>.S) with the engine's panda_cov_procs_* while a shell
loop starts programs on the other vCPU, then checks that every fastcov run is its own record with
exactly the program's blocks (a global filter, set by whichever vCPU switched last, drops some of
them).
"""
import argparse
import base64
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "programs"))
import testlib  # noqa: E402
import fastcov_programs  # noqa: E402
from testmachine import Agent, Machine  # noqa: E402

EXACT = {"x86_64": [0x120, 0x136, 0x160, 0x162, 0x16d, 0x179, 0x184, 0x19f],
         "aarch64": [0xb0, 0xb4, 0xd8, 0xdc, 0xec, 0xfc, 0x10c, 0x12c]}

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("outdir")
ap.add_argument("--runs", type=int, default=20)
opt = ap.parse_args()

m = Machine(opt.image, smp=2)
args = m.image["extra_args"]
kernel = args[args.index("-kernel") + 1]
isf = os.path.join(os.path.dirname(kernel), f"cosi.{os.path.basename(kernel).split('.', 1)[1]}.json.xz")
panda = m.panda()
agent = Agent(panda)
arch = panda.arch_name
panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_isf", {"isf": isf})


@panda.hypercall(testlib.MAGIC)
def hypercall(cpu):     # fastcov's own hypercalls do nothing here
    pass


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    agent.put("/tmp/fastcov", base64.b64decode(fastcov_programs.PROGRAMS[arch]))
    if panda.libpanda.panda_cov_procs_start(0, 1 << 47 if arch == "x86_64" else 1 << 48, 0, b"fastcov"):
        raise RuntimeError("panda_cov_procs_start: no process provider")
    agent.run("(while :; do /bin/true; done) & sleep 0; "
              f"for i in $(seq {opt.runs}); do /tmp/fastcov; done; kill $!")
    panda.end_analysis()


panda.run()
assert panda.libpanda.panda_cov_procs_write(opt.outdir.encode()) >= 0
with open(os.path.join(opt.outdir, "summary.json")) as f:
    sm = json.load(f)
procs = sm["processes"]
checks = testlib.Checks(arch)
checks.check("only fastcov", all(p["name"] == "fastcov" for p in procs), [p["name"] for p in procs])
checks.check(f"{opt.runs} fastcov records", len(procs) == opt.runs, len(procs))
bad = []
for p in procs:
    mods = []
    with open(os.path.join(opt.outdir, p["file"]), "rb") as f:
        data = f.read()
    head, bbs = data.split(b"BB Table: ", 1)
    for ln in head.decode().splitlines():
        if ln[:1].isspace() or ln[:1].isdigit():
            mods.append(ln.split(",")[-1].strip())
    bbs = bbs.split(b"\n", 1)[1]
    offs = sorted(int.from_bytes(bbs[i:i + 4], "little") for i in range(0, len(bbs), 8)
                  if mods[int.from_bytes(bbs[i + 6:i + 8], "little")] == "/tmp/fastcov")
    if offs != EXACT[arch] or p["unmapped"]:
        bad.append((p["pid"], list(map(hex, offs)), p["unmapped"]))
checks.check("every run: exactly fastcov's blocks", not bad, bad[:5])
sys.exit(checks.report())
