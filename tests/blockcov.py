"""Per-process block coverage as drcov (pandare2.drcov.DrcovCollector over the engine's
panda_cov_procs_*, with osi_isf as the process provider) and the engine's block list.

Run: panda-python tests/blockcov.py <dir>/debian-13-<arch>.json check filtered|all <outdir>
     panda-python tests/blockcov.py <dir>/debian-13-<arch>.json bench <config> <n> <outdir>

check: reverts to the root snapshot, uploads tests/programs/fastcov_<arch>.S (a static program at
0x400000 whose input is 0 unless a hypercall handler writes it, so every round takes the "bit
clear" path), and runs `sh -c '/tmp/fastcov; md5sum /etc/os-release'` (dash starts fastcov with
vfork and execs md5sum in place of itself).
- filtered (process=fastcov, edges): one drcov file, for fastcov only; its module table has
  /tmp/fastcov at 0x400000, and its blocks are exactly the program's eight (entry, loop head,
  bit-clear, exit, ...), never the bit-set block; the edges include loop head -> bit clear and
  bit clear -> loop head, none into bit set.
- all: md5sum and the shell are there too, with md5sum's blocks in its module; fastcov's vfork
  child is its own record (its pid) in the shell's address space before its exec; under 1 % of
  the blocks fall outside every module.

bench: the workload WORKLOAD n times, each after a revert to the root snapshot (and reset());
prints the host wall clock of each. config:
  none        nothing
  afl         the AFL map on md5sum's text without ASLR
  afl_user    the AFL map on all of user space
  blocks_text engine block list on md5sum's text, no process tracking
  blocks_raw  engine block list on all of user space, no process tracking (no osi)
  all         DrcovCollector, every process
  proc        DrcovCollector, process=md5sum
  edges       DrcovCollector, every process, edges
  osi         osi + osi_isf + an empty on_task_change subscriber
WORKLOAD=long in the environment: the longer workload (LONG_WORKLOAD)
"""
import json
import os
import struct
import sys
import time

PANDA_TEST = dict(area="coverage", tier="guest", fixture="cloud-debian-13",
                  arches=["x86_64", "aarch64", "riscv64"], plugins=["osi", "osi_isf"],
                  args=["{fixture}", "check", "filtered", "{work}"])

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pandare2 import Panda  # noqa: E402
from pandare2.drcov import DrcovCollector, USER_TOP  # noqa: E402
import testlib  # noqa: E402

IMAGE, CMD = sys.argv[1], sys.argv[2]
panda = Panda(generic=IMAGE)
ARCH = panda.arch_name
PIE_BASE = {"x86_64": 0x555555554000, "aarch64": 0xaaaaaaaa0000, "riscv64": 0x2aaaaaa000}.get(ARCH, 0)
WORKLOAD = ("setarch $(uname -m) -R sh -c 'for i in 1 2 3 4 5 6 7 8; do md5sum /usr/bin/bash /usr/bin/ls; "
            "done; ls -lR /usr/share/doc; sort -R /usr/share/dict/words 2>/dev/null' > /dev/null; echo done")
# The longer workload (about 25 s on x86_64 TCG, 8.4 s at a third of the loop counts): the same programs, more and longer runs, plus a few
# more (gzip, find, grep, awk) so more processes, libraries and exec/exit cycles happen.
LONG_WORKLOAD = ("""setarch $(uname -m) -R sh -c 'for i in $(seq 120); do md5sum /usr/bin/bash /usr/bin/ls; done; """
                 """for i in $(seq 8); do ls -lR /usr/share/doc; done; """
                 """for i in $(seq 10); do gzip -c /usr/bin/bash | gzip -dc | md5sum; done; """
                 """for i in 1 2; do find /usr/lib -name "*.so*" | head -2000 | xargs -n 50 ls -l; """
                 """grep -r -c GNU /usr/share/doc; done; sort -R /usr/share/dict/words 2>/dev/null' > /dev/null 2>&1; echo done""")
if os.environ.get("WORKLOAD") == "long":
    WORKLOAD = LONG_WORKLOAD
# fastcov_<arch>.S: block starts (input 0)
FASTCOV = {
    "x86_64": {"exact": [0x120, 0x136, 0x160, 0x162, 0x16d, 0x179, 0x184, 0x19f], "never": [0x173],
               "edges": [(0x16d, 0x179), (0x179, 0x16d)]},
    "aarch64": {"exact": [0xb0, 0xb4, 0xd8, 0xdc, 0xec, 0xfc, 0x10c, 0x12c], "never": [0xf4],
                "edges": [(0xec, 0xfc), (0xfc, 0xec)]},
    "riscv64": {"exact": [0xe8, 0xf0, 0x11c, 0x120, 0x138, 0x14c, 0x158, 0x17c], "never": [0x144],
                "edges": [(0x138, 0x14c), (0x14c, 0x138)]},
}


def load_osi():
    panda.load_plugin("osi", {"disable-autoload": "true"})
    panda.load_plugin("osi_isf")


def read_drcov(path):
    data = open(path, "rb").read()
    head, _, rest = data.partition(b"BB Table: ")
    line, _, blob = rest.partition(b"\n")
    n = int(line.split()[0])
    mods = []
    for ln in head.decode().splitlines():
        parts = [p.strip() for p in ln.split(",")]
        if len(parts) == 7 and parts[0].isdigit():
            mods.append((parts[6], int(parts[1], 16), int(parts[2], 16)))
    bbs = [struct.unpack_from("<IHH", blob, 8 * i) for i in range(n)]
    return mods, bbs


def check(label, outdir):
    checks = testlib.Checks(ARCH)
    out = os.path.join(outdir, label)
    load_osi()
    cov = DrcovCollector(panda, process="fastcov" if label.endswith("filtered") else None,
                         edges=label.endswith("filtered"))
    programs = []

    @panda.ppp("osi_isf", "on_osi_isf_program")
    def program(cpu, prog):
        # osi_isf's services from Python: the current process's key and name, and its images
        api, ffi = panda.plugins["osi_isf"], panda.ffi
        pid, start, n, name = ffi.new("int32_t *"), ffi.new("uint64_t *"), ffi.new("uint32_t *"), ffi.new("char[64]")
        if not api.osi_isf_current_process_key(cpu, pid, start) or not api.osi_isf_current_process_name(cpu, name, 64):
            return
        imgs = api.osi_isf_get_images(cpu, 0, n)
        paths = [ffi.string(ffi.cast("OsiIsfImage *", imgs)[i].path).decode() for i in range(n[0])]
        api.osi_isf_free_images(imgs, n[0])
        programs.append((ffi.string(prog.name).decode(), prog.pid, pid[0], start[0], prog.start_time,
                         ffi.string(name).decode(), paths))

    @panda.hypercall(testlib.MAGIC)
    def hypercall(cpu):   # the program's hypercalls do nothing here (aarch64's would be UNDEF)
        pass

    @panda.queue_blocking
    def drive():
        panda.revert_sync("root")
        cov.start()
        testlib.upload(panda, "fastcov", ARCH)
        # dash starts fastcov with vfork (the child runs in the shell's address space until its
        # exec) and execs md5sum in place of itself
        panda.run_serial_cmd("sh -c '/tmp/fastcov; md5sum /etc/os-release'")
        panda.end_analysis()

    panda.run()
    sm = cov.write(out)
    procs = sm["processes"]
    testlib.progress(f"{label}: switches={sm['switches']} snapshots={sm['map_snapshots']} "
                     f"stray={sm['stray_blocks']} {[(p['name'], p['blocks'], p['edges'], p['unmapped'], p['snapshots'][:6]) for p in procs]}")
    md5 = [p for p in programs if p[0] == "md5sum"]
    checks.check("on_osi_isf_program from Python, with the current key, name and images",
                 bool(md5) and md5[0][1] == md5[0][2] and md5[0][3] == md5[0][4] and md5[0][5] == "md5sum"
                 and any(x.endswith("/md5sum") for x in md5[0][6]), [p[:6] for p in programs])
    checks.check("every recorded block in a process record", sm["stray_blocks"] == 0, sm["stray_blocks"])
    if label.endswith("filtered"):
        check_filtered(checks, out, procs)
    else:
        check_all(checks, out, procs)
    sys.exit(checks.report())


def check_filtered(checks, out, f):
    checks.check("filtered: only fastcov", len(f) >= 1 and all(p["name"] == "fastcov" for p in f),
                 [p["name"] for p in f])
    exp = FASTCOV.get(ARCH)
    if not f:
        return
    mods, bbs = read_drcov(os.path.join(out, f[0]["file"]))
    mod = [i for i, m in enumerate(mods) if m[0] == "/tmp/fastcov"]
    checks.check("module /tmp/fastcov at 0x400000", bool(mod) and mods[mod[0]][1] == 0x400000, mods)
    offs = {b[0] for b in bbs if mod and b[2] == mod[0]}
    others = [(mods[b[2]][0] if b[2] < len(mods) else b[2], hex(b[0])) for b in bbs if not mod or b[2] != mod[0]]
    checks.check("all blocks in fastcov", not others and f[0]["unmapped"] == 0, (others[:20], f[0]["unmapped"]))
    print("  blocks:", sorted(map(hex, offs)))
    checks.check("exactly the expected blocks", sorted(offs) == exp["exact"], sorted(map(hex, offs)))
    checks.check("bit-set block never ran", not any(o in offs for o in exp["never"]), "")
    edges = set()
    for ln in open(os.path.join(out, f[0]["file"].replace(".drcov", ".edges.csv"))).readlines()[1:]:
        a, ao, b, bo = ln.strip().split(",")
        if a == b == "fastcov":
            edges.add((int(ao, 16), int(bo, 16)))
    print("  edges:", sorted((hex(a), hex(b)) for a, b in edges))
    checks.check("expected edges", all(e in edges for e in exp["edges"]), sorted(edges))
    checks.check("no edge into bit-set", not any(e[1] in exp["never"] for e in edges), "")


def check_all(checks, out, a):
    names = {p["name"] for p in a}
    fc = [p for p in a if p["name"] == "fastcov"]
    if fc:
        # the vfork child's blocks before its exec are its own (pid), in the shell's address space
        child = [p for p in a if p["pid"] == fc[0]["pid"] and p["name"] == "sh"]
        parent = [p for p in a if child and p["asid"] == child[0]["asid"] and p["pid"] != fc[0]["pid"]]
        checks.check("vfork child before exec: its own record, in its parent's address space",
                     bool(child) and bool(parent),
                     [(p["name"], p["pid"], p["asid"], p["blocks"]) for p in a if p["name"] in ("sh", "fastcov")])
    blocks, unmapped = sum(p["blocks"] for p in a), sum(p["unmapped"] for p in a)
    checks.check("unmapped blocks under 1 %", unmapped * 100 < blocks, (unmapped, blocks))
    checks.check("unfiltered: fastcov, md5sum and more", {"fastcov", "md5sum"} <= names and len(names) > 2, names)
    md5 = [p for p in a if p["name"] == "md5sum"]
    if md5:
        mods, bbs = read_drcov(os.path.join(out, md5[0]["file"]))
        paths = [m[0] for m in mods]
        main = [i for i, m in enumerate(mods) if m[0].endswith("/md5sum")]
        print("  md5sum modules:", paths, "unmapped:", md5[0]["unmapped"])
        checks.check("md5sum: its own module and libc", bool(main) and any("libc.so" in p for p in paths), paths)
        checks.check("md5sum: blocks in md5sum", bool(main) and sum(1 for b in bbs if b[2] == main[0]) > 50,
                     len(bbs))
    fc = [p for p in a if p["name"] == "fastcov"]
    if fc:
        mods, bbs = read_drcov(os.path.join(out, fc[0]["file"]))
        mod = [i for i, m in enumerate(mods) if m[0] == "/tmp/fastcov"]
        offs = sorted(b[0] for b in bbs if mod and b[2] == mod[0])
        checks.check("unfiltered: fastcov's blocks exact too", offs == FASTCOV[ARCH]["exact"], list(map(hex, offs)))


def bench(config, n, outdir):
    text_hi = PIE_BASE + 0x100000
    cov = None
    if config in ("all", "proc", "edges", "osi"):
        load_osi()
    if config in ("all", "proc", "edges"):
        cov = DrcovCollector(panda, process="md5sum" if config.endswith("proc") else None, edges=config.endswith("edges"))
    if config == "osi":
        @panda.ppp("osi", "on_task_change")
        def tc(cpu):
            pass
    times = []

    @panda.queue_blocking
    def drive():
        for i in range(n):
            panda.revert_sync("root")
            if cov:
                cov.reset()
            if i == 0:
                if config == "afl":
                    panda.enable_fast_coverage(1 << 16, PIE_BASE, text_hi)
                elif config == "afl_user":
                    panda.enable_fast_coverage(1 << 16, 0, USER_TOP[ARCH])
                elif config == "blocks_text":
                    panda.enable_block_coverage(PIE_BASE, text_hi)
                elif config == "blocks_raw":
                    panda.enable_block_coverage(0, USER_TOP[ARCH])
                elif cov:
                    cov.start()
            t0 = time.monotonic()
            out = panda.run_serial_cmd(WORKLOAD, timeout=600)
            times.append(time.monotonic() - t0)
            print(f"BENCH {ARCH} {config} rep={i} t={times[-1]:.3f} out={out.strip()[-20:]!r}", flush=True)
        panda.end_analysis()

    panda.run()
    s = sorted(times[1:]) if len(times) > 1 else times
    print(f"BENCHSUM {ARCH} {config} n={len(s)} median={s[len(s) // 2]:.3f} min={s[0]:.3f} max={s[-1]:.3f} "
          f"first={times[0]:.3f}", flush=True)
    t0 = time.monotonic()
    if cov:
        sm = cov.write(outdir)
        tot = sum(p["blocks"] for p in sm["processes"])
        print(f"BENCHCOV {ARCH} {config} processes={len(sm['processes'])} blocks={tot} "
              f"edges={sum(p['edges'] for p in sm['processes'])} switches={sm['switches']} "
              f"snapshots={sm['map_snapshots']} stray={sm['stray_blocks']} "
              f"write_s={time.monotonic() - t0:.3f}", flush=True)
    elif config.startswith("blocks_"):
        print(f"BENCHCOV {ARCH} {config} entries={len(panda.block_coverage())} "
              f"asids={len({b[0] for b in panda.block_coverage()})}", flush=True)


if CMD == "check":
    check(sys.argv[3], sys.argv[4])
else:
    bench(sys.argv[3], int(sys.argv[4]), sys.argv[5])
