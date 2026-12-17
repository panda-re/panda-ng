"""Per-process coverage with two vCPUs: the process filter is per vCPU, so it is exact while other
processes run on the other vCPU.

Run: panda-python tests/blockcov_smp.py <dir>/busybox-<arch>.json <outdir> [--runs N] [--smp N] [--edges]

On a busybox test machine with --smp 2 and osi_isf (the kernel's ISF next to it), records only
fastcov (tests/programs/fastcov_<arch>.S) with pandare2.drcov.DrcovCollector while a shell loop starts programs on
the other vCPU, then checks that every fastcov run is its own record with exactly the program's
blocks (a global filter, set by whichever vCPU switched last, drops some of them).

Arches without the expected offsets below (fastcov_<arch>.S there is the loop alone, without the
hypercalls) check that every run has the same blocks, the entry among them, and a loop edge pair.
--smp 1 for the machines that boot one CPU (MIPS without an MT SMP kernel).
"""
import argparse
import base64
import json
import os
import sys

PANDA_TEST = dict(area="coverage", tier="guest", fixture="testmachine",
                  arches=["x86_64", "i386", "aarch64", "arm", "riscv64", "mipsel", "mips",
                          "mips64el", "mips64", "ppc", "ppc64", "ppc64le", "loongarch64"],
                  plugins=["osi", "osi_isf"], variants=dict(smp=dict(values=[2], default=2)),
                  args=["{fixture}", "{work}", "--smp", "1"])   # --smp 1 where the machine boots one CPU

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "programs"))
import testlib  # noqa: E402
import fastcov_programs  # noqa: E402
from testmachine import Agent, Machine, agent_key  # noqa: E402
from pandare2.drcov import DrcovCollector  # noqa: E402

EXACT = {"x86_64": [0x120, 0x136, 0x160, 0x162, 0x16d, 0x179, 0x184, 0x19f],
         "aarch64": [0xb0, 0xb4, 0xd8, 0xdc, 0xec, 0xfc, 0x10c, 0x12c],
         "riscv64": [0xe8, 0xf0, 0x11c, 0x120, 0x138, 0x14c, 0x158, 0x17c]}

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("outdir")
ap.add_argument("--runs", type=int, default=20)
ap.add_argument("--edges", action="store_true", help="record edges too, and check fastcov's loop edges")
ap.add_argument("--smp", type=int, default=2)
opt = ap.parse_args()

m = Machine(opt.image, smp=opt.smp)
args = m.image["extra_args"]
kernel = args[args.index("-kernel") + 1]
# the ISF is named for the kernel's arch suffix (zImage.arm64, vmlinuz.efi.loongarch64)
isf = os.path.join(os.path.dirname(kernel), f"cosi.{os.path.basename(kernel).rsplit('.', 1)[1]}.json.xz")
panda = m.panda()
agent = Agent(panda)
arch = panda.arch_name
prog = agent_key(m.image)      # fastcov's build: ppc64le for a little-endian ppc64 kernel
panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_isf", {"isf": isf})
cov = DrcovCollector(panda, process="fastcov", edges=opt.edges)
# fastcov's loop: its two blocks run each other (as tests/blockcov.py's FASTCOV)
EDGES = {"x86_64": {(0x16d, 0x179), (0x179, 0x16d)}, "aarch64": {(0xec, 0xfc), (0xfc, 0xec)},
         "riscv64": {(0x138, 0x14c), (0x14c, 0x138)}}


@panda.hypercall(testlib.MAGIC)
def hypercall(cpu):     # fastcov's own hypercalls do nothing here
    pass


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    agent.put("/tmp/fastcov", base64.b64decode(fastcov_programs.PROGRAMS[prog]))
    cov.start()
    agent.run("(while :; do /bin/true; done) & sleep 0; "
              f"for i in $(seq {opt.runs}); do /tmp/fastcov; done; kill $!")
    panda.end_analysis()


panda.run()
rep = json.loads(panda.ffi.string(panda.plugins["osi_isf"].osi_isf_report()).decode())
caps = rep["capabilities"]
print("OSICAPS", prog, f"smp={opt.smp}", "pairing=" + rep["pairing"]["state"],
      " ".join(f"{c}={caps[c]['status']}:{caps[c].get('strategy', '-')}" for c in ("current", "task_change", "tasks", "mappings")
               if c in caps), flush=True)
sm = cov.write(opt.outdir)
procs = sm["processes"]
print("SMPCOV", prog, f"records={len(procs)} switches={sm['switches']} stray={sm['stray_blocks']} "
      f"unmapped={sum(p['unmapped'] for p in procs)}", flush=True)
checks = testlib.Checks(arch)
checks.check("only fastcov", all(p["name"] == "fastcov" for p in procs), [p["name"] for p in procs])
checks.check(f"{opt.runs} fastcov records", len(procs) == opt.runs, len(procs))
checks.check("every recorded block in a process record", sm["stray_blocks"] == 0, sm["stray_blocks"])
bad, sets = [], []
elf = base64.b64decode(fastcov_programs.PROGRAMS[prog])
entry = int.from_bytes(elf[24:24 + 4 * elf[4]], "big" if elf[5] == 2 else "little") - 0x400000   # e_entry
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
    sets.append(offs)
    if offs != EXACT.get(arch, offs) or p["unmapped"] or entry not in offs or len(offs) < 4:
        bad.append((p["pid"], list(map(hex, offs)), p["unmapped"]))
print("  blocks:", sorted({tuple(map(hex, o)) for o in sets}))
checks.check("every run: exactly fastcov's blocks" if arch in EXACT else
             "every run: the same fastcov blocks, the entry among them", not bad and len({tuple(o) for o in sets}) <= 1,
             bad[:5])
if opt.edges:
    noedge = []
    for p in procs:
        with open(os.path.join(opt.outdir, p["file"].replace(".drcov", ".edges.csv"))) as f:
            got = {(int(r[1], 16), int(r[3], 16)) for r in (ln.strip().split(",") for ln in f.readlines()[1:])
                   if r[0] == r[2] == "fastcov"}
        loop = EDGES[arch] if arch in EDGES else {(a, b) for a, b in got if (b, a) in got and a != b}
        if not loop or not loop <= got:
            noedge.append((p["pid"], sorted(map(hex, sum(map(list, got), [])))))
    checks.check("every run: fastcov's loop edges", not noedge, noedge[:5])
sys.exit(checks.report())
