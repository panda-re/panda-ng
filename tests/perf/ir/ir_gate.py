#!/usr/bin/env python3
"""ir_gate.py: the syscall-path Ir gate. Host instructions (callgrind Ir) per guest system call,
stock QEMU against the engine, per guest arch.

  ir_gate.py --stock STOCK --engine ENGINE [--arch x86_64,aarch64] [--samples 3] [--out DIR]
  ir_gate.py --summarize DIR          (judge the runs already in DIR again)

STOCK is a prefix with bin/qemu-system-<arch> (`nix build .#qemu-stock-irgate`: .#qemu-stock with
the test kernel's AArch64 hypercall instruction as a no-op, stock-a64-hypercall.patch); ENGINE a prefix with
lib/libpanda-<arch>-softmmu.so, bin/qemu-system-<arch>, share/qemu and include/ (`nix build
.#engine`). The engine modes run libpanda-<arch>-softmmu.so through launcher/panda-qemu.c (built
here), as pandare2, .#qemu's qemu-system-<arch> and Penguin do: the shared object is
position-independent with dynamic TLS, so the engine's executables understate its cost (idleexe
shows by how much). Every mode runs the same command line: the
6.13 test kernel (engine/tests/guest's KERNEL_DIR) with an initrd of busybox and scwork.c, smp1,
no disk, no NIC, -icount shift=3 (--icount). scwork runs three windows of N iterations, getppid (1 call), pipe and zero (a
1-byte write and read, 2 calls), with a pause on each side. Each run is under callgrind with
instrumentation off; this script turns it on at the guest's "IW-ON" line and dumps and turns it
off at "IW-OFF", so a dump holds one window. The figure is the vCPU thread's Ir (the thread with
the most) in the window, less its Ir in an empty window run just before (the pauses and console
lines), per call; both without TCG translation (tb_gen_code and what it calls), which varies with
what a window happens to translate first and is not the cost of running the system-call path. Per configuration the minimum over samples drops the timer interrupts that
land in a window (with -icount, few), and the spread (max/min - 1) is the noise.

Modes (each a configuration run --samples times; the engine ones load nothing else):
  stock     stock QEMU
  idle      the engine, nothing loaded
  idleexe   the engine's qemu-system-<arch> executable, nothing loaded (reported, not judged)
  watch0    the engine with tests/plugins/scwatch: the native ABI declared, nothing wanted
  watch1e   scwatch watching getppid, entry only
  watch1    scwatch watching getppid, entry and return
  watch1x   scwatch watching getppid, entry only after its return was wanted and dropped (the
            return sites translated, no return wanted)
  watchall  scwatch watching every number, entry and return

Checks (thresholds in ir_gate.json next to this file, or --thresholds):
  idle      idle/stock - 1, per window, at most idle_vs_stock_max[arch] (or [arch][window])
  unwatched watch0/idle - 1 on every window, and watch1/idle - 1 on pipe and zero (numbers it does
            not watch), at most unwatched_max
  entry     watch1e - idle on getppid, Ir per call, at most watch_entry_max_ir
  disarmed  watch1x - watch1e on getppid, Ir per call, at most watch_disarmed_max_ir
  pair      watch1 - idle on getppid and watchall - idle on every window, Ir per call, at most
            watch_pair_max_ir (both include scwatch's callback: two relaxed atomic adds)
  noise     a spread above noise_max in any configuration marks the run NOISY
A check with a configuration missing fails. scwatch's exit line (calls seen) must show entries
for the watch modes and returns for watch1 and watchall, or the run fails.

Exit: 0 pass, 1 a check failed, 2 no check failed but the run was NOISY (repeat it).

Environment (defaults: engine/tests/guest/env.sh's, as prepare.sh lays them out):
  KERNEL_DIR    linux_builder kernels: 6.13/bzImage.x86_64, 6.13/zImage.arm64
  BUSYBOX_DIST  <arch>/busybox (static)
  ZCC           a C cross compiler taking -target (zig cc)
  CC            the host compiler for scwatch (cc)
  LAUNCH        a command prefix for each run (e.g. a slot or memory guard that execs its args)
A valgrind boot takes 2-4 minutes; --jobs runs that many at once (memory: ~1 GB each).
"""
import argparse, concurrent.futures, glob, json, os, re, shlex, shutil, signal, subprocess, sys
import tempfile, time

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, HERE)
import cgsum  # noqa: E402

MODES = ["stock", "idle", "idleexe", "watch0", "watch1e", "watch1x", "watch1", "watchall"]
PLUGIN_ARGS = {"watch0": "watch=none", "watch1e": "watch=%(getppid)d,ret=off",
               "watch1x": "watch=%(getppid)d,ret=dropped", "watch1": "watch=%(getppid)d,ret=on",
               "watchall": "watch=all,ret=on"}
ARCH = {
    "x86_64": {"m": ["-M", "pc"], "kernel": "bzImage.x86_64", "con": "ttyS0", "zt": "x86_64-linux-musl",
               "getppid": 110},
    "aarch64": {"m": ["-M", "virt", "-cpu", "cortex-a57"], "kernel": "zImage.arm64", "con": "ttyAMA0",
                "zt": "aarch64-linux-musl", "getppid": 173},
}
WINDOWS = ["getppid", "pipe", "zero"]


def guest_env():
    g = os.path.join(ROOT, "engine", "tests", "guest")
    return {
        "KERNEL_DIR": os.environ.get("KERNEL_DIR", os.path.join(g, "dl", "kernels")),
        "BUSYBOX_DIST": os.environ.get("BUSYBOX_DIST", os.path.join(g, "dl", "busybox-dist")),
        "ZCC": os.environ.get("ZCC", os.path.join(g, "dl", "zig", "bin", "python") + " -m ziglang cc"),
    }


def build_initrd(arch, out, env):
    """busybox + init + static scwork, as a newc cpio, gzip'd."""
    root = tempfile.mkdtemp(prefix="irgate-initrd.")
    try:
        for d in ("bin", "proc", "sys", "dev"):
            os.makedirs(os.path.join(root, d))
        shutil.copy(os.path.join(env["BUSYBOX_DIST"], arch, "busybox"), os.path.join(root, "bin", "busybox"))
        shutil.copy(os.path.join(HERE, "init"), os.path.join(root, "init"))
        subprocess.run(shlex.split(env["ZCC"]) + ["-target", ARCH[arch]["zt"], "-static", "-O2",
                       os.path.join(HERE, "scwork.c"), "-o", os.path.join(root, "scwork")], check=True)
        for f in ("bin/busybox", "init", "scwork"):
            os.chmod(os.path.join(root, f), 0o755)
        names = "\n".join([".", "bin", "bin/busybox", "dev", "init", "proc", "scwork", "sys"]) + "\n"
        cpio = subprocess.run(["cpio", "-o", "-H", "newc"], cwd=root, input=names.encode(),
                              capture_output=True, check=True).stdout
        dst = os.path.join(out, "initrd-%s.gz" % arch)
        with open(dst, "wb") as f:
            subprocess.run(["gzip", "-n", "-1"], input=cpio, stdout=f, check=True)
        return dst
    finally:
        shutil.rmtree(root)


def build_plugin(engine, out):
    """tests/plugins/scwatch against the engine's headers (qemu-plugin.h, panda/syscall-pair.h)."""
    inc = [os.path.dirname(p) for p in glob.glob(os.path.join(engine, "include", "**", "qemu-plugin.h"),
                                                 recursive=True)]
    if not inc:
        raise SystemExit("no qemu-plugin.h under %s/include" % engine)
    glib = subprocess.run(["pkg-config", "--cflags", "glib-2.0"], capture_output=True, text=True).stdout.split()
    dst = os.path.join(out, "libscwatch.so")
    subprocess.run(shlex.split(os.environ.get("CC", "cc")) + ["-shared", "-fPIC", "-O2", "-Wall", "-o", dst,
                   os.path.join(ROOT, "tests", "plugins", "scwatch", "scwatch.c"), "-I" + inc[0],
                   "-I" + os.path.join(engine, "include")] + glib, check=True)
    return dst


def build_launcher(engine, out):
    """launcher/panda-qemu.c as OUT/so/bin/qemu-system-<arch>, finding firmware in OUT/so/share."""
    d = os.path.join(out, "so")
    os.makedirs(os.path.join(d, "bin"), exist_ok=True)
    if not os.path.exists(os.path.join(d, "share")):
        os.symlink(os.path.join(engine, "share"), os.path.join(d, "share"))
    exe = os.path.join(d, "bin", "panda-qemu")
    # the engine's C library (a nix engine's may be newer than the host's): its executable's loader
    interp = re.search(r"interpreter: (\S+?)\]", subprocess.run(
        ["readelf", "-l", os.path.join(engine, "bin", "qemu-system-x86_64")], capture_output=True,
        text=True).stdout)
    ld = ["-Wl,--dynamic-linker=" + interp.group(1), "-Wl,-rpath," + os.path.dirname(interp.group(1))] if interp else []
    subprocess.run(shlex.split(os.environ.get("CC", "cc")) + ["-O2", "-o", exe,
                   os.path.join(ROOT, "launcher", "panda-qemu.c"), "-ldl"] + ld, check=True)
    for x in ARCH:
        link = os.path.join(d, "bin", "qemu-system-" + x)
        if not os.path.exists(link):
            os.symlink("panda-qemu", link)
    os.environ["PANDA_QEMU_LIBDIR"] = os.path.join(engine, "lib")
    return d


def qemu_argv(prefix, arch, kernel_dir, initrd, n, pause, plugin=None, icount=None):
    a = ARCH[arch]
    argv = [os.path.join(prefix, "bin", "qemu-system-" + arch)] + a["m"] + [
        "-m", "512M", "-smp", "1", "-nographic", "-no-reboot", "-nic", "none",
        "-kernel", os.path.join(kernel_dir, "6.13", a["kernel"]), "-initrd", initrd,
        "-append", "console=%s nokaslr norandmaps panic=-1 oops=panic quiet no_timer_check pt=all:%d:%d"
        % (a["con"], n, pause)]
    if icount is not None and icount >= 0:
        argv += ["-icount", "shift=%d" % icount]
    if plugin:
        argv += ["-plugin", plugin]
    return argv


def run_one(d, argv, timeout):
    """One run under callgrind; window toggles from the console. Writes d/windows.json."""
    os.makedirs(d, exist_ok=True)
    for f in glob.glob(os.path.join(d, "*")):
        os.unlink(f)
    vg = ["valgrind", "--tool=callgrind", "--instr-atstart=no", "--separate-threads=yes",
          "--smc-check=all-non-file", "--callgrind-out-file=%s/cg.out" % d]
    inner = "echo $$ > %s/vg.pid; exec %s" % (shlex.quote(d), " ".join(map(shlex.quote, vg + argv)))
    cmd = shlex.split(os.environ.get("LAUNCH", "")) + ["sh", "-c", inner]
    open(os.path.join(d, "cmd"), "w").write(" ".join(map(shlex.quote, cmd)) + "\n")
    con = open(os.path.join(d, "console"), "wb")
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=con, stderr=open(os.path.join(d, "stderr"), "wb"),
                         start_new_session=True)
    pat = re.compile(r"IW-(ON|OFF) (\S+) (\d+)\r?\n")
    windows, pos, k, t0 = [], 0, 0, time.time()

    def ctl(*a):
        try:
            pid = open(os.path.join(d, "vg.pid")).read().strip()
        except OSError:
            return
        subprocess.run(["callgrind_control", *a, pid], capture_output=True)

    while p.poll() is None:
        if time.time() - t0 > timeout:
            os.killpg(p.pid, signal.SIGKILL)    # this run's own process group
            p.wait()
            break
        time.sleep(0.02)
        data = open(os.path.join(d, "console"), "rb").read().decode(errors="replace")
        for m in pat.finditer(data, pos):
            pos = m.end()
            if m.group(1) == "ON":
                ctl("-i", "on")
            else:
                k += 1
                ctl("--dump=" + m.group(2))
                ctl("-i", "off")
                windows.append({"name": m.group(2), "n": int(m.group(3)), "dump": k})
    json.dump(windows, open(os.path.join(d, "windows.json"), "w"), indent=1)
    return p.returncode


def scwatch_line(d):
    try:
        m = re.search(r"SCWATCH .*entries=(\d+) returns=(\d+)", open(os.path.join(d, "stderr"), errors="replace").read())
    except OSError:
        return None
    return (int(m.group(1)), int(m.group(2))) if m else None


def collect(out):
    """{(arch, mode): {window: [Ir per call, per sample]}}, and per-run problems"""
    data, problems = {}, []
    for d in sorted(glob.glob(os.path.join(out, "runs", "*.*.*"))):
        arch, mode, s = os.path.basename(d).split(".")
        # Ir run (translation excluded: which code a window happens to translate varies run to run)
        tot = {w["name"]: (v["total"] - cgsum.translate_ir(v), cgsum.per_op(w)) for w, v, _ in cgsum.windows(d)}
        # each window less its empty twin (<name>-0): the pauses and console lines drop out
        got = {w: (t - tot[w + "-0"][0]) / n for w, (t, n) in tot.items() if n and w + "-0" in tot}
        for w, v in list(got.items()):
            if v <= 0:      # a toggle that missed its pause
                problems.append("%s: window %s %.0f Ir/call" % (os.path.basename(d), w, v))
                del got[w]
        if sorted(got) != sorted(WINDOWS):
            problems.append("%s: windows %s" % (os.path.basename(d), sorted(got)))
        if mode.startswith("watch"):
            sw = scwatch_line(d)
            if sw is None:
                problems.append("%s: no SCWATCH line" % os.path.basename(d))
            elif mode == "watch0" and sw != (0, 0):
                problems.append("%s: watch0 saw calls %s" % (os.path.basename(d), sw))
            elif mode != "watch0" and (sw[0] == 0 or (mode not in ("watch1e", "watch1x")) != (sw[1] > 0)):
                problems.append("%s: scwatch saw entries=%d returns=%d" % ((os.path.basename(d),) + sw))
        for w, v in got.items():
            data.setdefault((arch, mode), {}).setdefault(w, []).append(v)
    return data, problems


def judge(out, th):
    data, problems = collect(out)
    rows, checks = [], []
    archs = sorted({a for a, _ in data})
    noisy = False
    for (a, m), ws in sorted(data.items()):
        for w, vs in sorted(ws.items()):
            spread = max(vs) / min(vs) - 1
            noisy |= spread > th["noise_max"]
            rows.append({"arch": a, "mode": m, "window": w, "samples": vs, "min": min(vs), "spread": spread})

    def mn(a, m, w):
        vs = data.get((a, m), {}).get(w)
        return min(vs) if vs else None

    def check(name, a, w, val, limit, unit, base, cur):
        ok = val is not None and val <= limit
        checks.append({"check": name, "arch": a, "window": w, "value": val, "limit": limit, "unit": unit,
                       "base": base, "cur": cur, "ok": ok})

    for a in archs:
        for w in WINDOWS:
            s, i = mn(a, "stock", w), mn(a, "idle", w)
            lim = th["idle_vs_stock_max"][a]
            lim = lim[w] if isinstance(lim, dict) else lim
            check("idle", a, w, i / s - 1 if s and i else None, lim, "ratio", s, i)
            z = mn(a, "watch0", w)
            check("unwatched watch0", a, w, z / i - 1 if z and i else None, th["unwatched_max"], "ratio", i, z)
            if w != "getppid":
                u = mn(a, "watch1", w)
                check("unwatched watch1", a, w, u / i - 1 if u and i else None, th["unwatched_max"], "ratio", i, u)
            x = mn(a, "watchall", w)
            check("pair watchall", a, w, x - i if x and i else None, th["watch_pair_max_ir"], "Ir", i, x)
        i = mn(a, "idle", "getppid")
        e, p = mn(a, "watch1e", "getppid"), mn(a, "watch1", "getppid")
        check("entry watch1e", a, "getppid", e - i if e and i else None, th["watch_entry_max_ir"], "Ir", i, e)
        x = mn(a, "watch1x", "getppid")
        check("disarmed watch1x", a, "getppid", x - e if x and e else None, th["watch_disarmed_max_ir"], "Ir", e, x)
        check("pair watch1", a, "getppid", p - i if p and i else None, th["watch_pair_max_ir"], "Ir", i, p)
    fail = bool(problems) or not checks or not all(c["ok"] for c in checks)
    verdict = "FAIL" if fail else "NOISY" if noisy else "PASS"
    res = {"verdict": verdict, "thresholds": th, "problems": problems, "rows": rows, "checks": checks}
    json.dump(res, open(os.path.join(out, "result.json"), "w"), indent=1)

    print("| arch | mode | window | min Ir/call | samples | spread |")
    print("|---|---|---|---|---|---|")
    for r in rows:
        print("| %s | %s | %s | %.0f | %s | %.2f%% |" % (r["arch"], r["mode"], r["window"], r["min"],
              " ".join("%.0f" % v for v in r["samples"]), 100 * r["spread"]))
    print()
    print("| check | arch | window | base | config | value | limit | verdict |")
    print("|---|---|---|---|---|---|---|---|")
    for c in checks:
        f = (lambda v: "%+.2f%%" % (100 * v)) if c["unit"] == "ratio" else (lambda v: "%+.0f Ir" % v)
        lim = f(c["limit"])
        lim = lim.lstrip("+") if c["limit"] >= 0 else lim
        print("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
            c["check"], c["arch"], c["window"], "%.0f" % c["base"] if c["base"] else "-",
            "%.0f" % c["cur"] if c["cur"] else "-", f(c["value"]) if c["value"] is not None else "missing",
            lim, "ok" if c["ok"] else "FAIL"))
    for p in problems:
        print("problem:", p)
    print("verdict:", verdict)
    return {"PASS": 0, "FAIL": 1, "NOISY": 2}[verdict]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--stock")
    ap.add_argument("--engine")
    ap.add_argument("--arch", default="x86_64,aarch64")
    ap.add_argument("--modes", default=",".join(MODES))
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--n", type=int, default=50000, help="iterations per window")
    ap.add_argument("--pause", type=int, default=1500, help="guest ms around each window: callgrind's "
                    "toggle has to land in it (callgrind_control takes up to ~1 s on a loaded host)")
    ap.add_argument("--icount", type=int, default=3, metavar="SHIFT",
                    help="guest time from instructions (-icount shift=SHIFT; -1: host time, as without "
                    "-icount). Guest timers then fire at the same instructions in every run, whatever "
                    "the host's load; the per-TB instruction counting is in every mode alike")
    ap.add_argument("--timeout", type=int, default=1800, help="seconds per run")
    ap.add_argument("--out")
    ap.add_argument("--thresholds", default=os.path.join(HERE, "ir_gate.json"))
    ap.add_argument("--summarize", metavar="DIR")
    a = ap.parse_args()
    th = json.load(open(a.thresholds))
    if a.summarize:
        return judge(a.summarize, th)
    if not (a.stock and a.engine):
        ap.error("--stock and --engine are required")
    out = os.path.abspath(a.out or tempfile.mkdtemp(prefix="irgate."))
    os.makedirs(os.path.join(out, "runs"), exist_ok=True)
    env = guest_env()
    archs, modes = a.arch.split(","), a.modes.split(",")
    initrd = {x: build_initrd(x, out, env) for x in archs}
    so = build_launcher(os.path.abspath(a.engine), out)
    plugin = build_plugin(os.path.abspath(a.engine), out) if any(m.startswith("watch") for m in modes) else None
    jobs = []
    for s in range(1, a.samples + 1):       # sample-major: a batch runs every configuration at once
        for x in archs:
            for m in modes:
                pre = os.path.abspath(a.stock if m == "stock" else a.engine if m == "idleexe" else so)
                pl = plugin + "," + PLUGIN_ARGS[m] % ARCH[x] if m in PLUGIN_ARGS else None
                jobs.append((os.path.join(out, "runs", "%s.%s.%d" % (x, m, s)),
                             qemu_argv(pre, x, env["KERNEL_DIR"], initrd[x], a.n, a.pause, pl, a.icount)))
    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        futs = {ex.submit(run_one, d, argv, a.timeout): d for d, argv in jobs}
        for f in concurrent.futures.as_completed(futs):
            print("done %s rc=%s" % (os.path.basename(futs[f]), f.result()), file=sys.stderr, flush=True)
    # the profiles are kept: cgsum.py diff BASE_RUN RUN WINDOW explains a regression per function
    print("out:", out, file=sys.stderr)
    return judge(out, th)


if __name__ == "__main__":
    sys.exit(main())
