"""@panda.hypercall and the guest_hypercall callbacks, the same under KVM and TCG.

Run: panda-python tests/hypercall_accel.py <images>/busybox-<arch>.json [--accel tcg|kvm] [--bench]
(an image from tests/mkbusybox.py: its kernel, with tests/programs/hcall.c as /init, which makes the
hypercalls the host asks for and reports what each left in its registers). x86_64 runs under TCG and
under KVM, where the KVM part is skipped without /dev/kvm; the other arches run under TCG. Each run is
a child process:
- calls: a handler gets the magic and the arguments, reads and writes guest memory, sets the return
  register and another one, and the guest sees them (x86_64: a vector register too); a magic nobody handles leaves the return register
  as it was; observe_only sees the call and doesn't answer; after_guest_hypercall names the answerer
  and the answer; disable_hypercall, from another handler; an embedding-API consumer
  (panda_set_guest_hypercall_callback) goes first, and what it declines reaches the handler;
- raise: an exception in a handler ends the run, and run() raises it;
- smp (x86_64, aarch64): two vCPUs in the same handler at once, while another thread registers and
  removes other handlers.
--bench times a call: nobody's, an embedding-API consumer's and @panda.hypercall's (Python handlers).
"""
import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

from testlib import Checks, progress, skip_undeclared
from mkbusybox import cpio_newc, empty_qcow2

PANDA_TEST = dict(area="api", tier="guest", fixture="busybox",
                  arches=["x86_64", "aarch64", "arm", "riscv64", "mipsel", "mips", "mips64el", "mips64",
                          "ppc", "ppc64", "ppc64le", "loongarch64"], timeout=900)

NEXT = 0x50416778
CALL, LOOP, SMP, MEM = 1, 2, 3, 4
MEM_INIT, MEM_NEW = 0x1122334, 0x5566778
MAGICS = range(0x51000000, 0x5100000a)
M_RW, M_REG, M_NONE, M_OBS, M_OFF, M_EMB, M_DECL, M_SMP, M_RAISE, M_LIST = MAGICS
OP, A, B, C = 0x1234, 0x23456, 0x3456789, 0x456789a
NSMP = 20000
OTHER = {"x86_64": "RBX", "aarch64": "X3"}      # the "other register" of hcall.c's CALL
XMM = bytes(range(0x30, 0x40))
TIMEOUT = 240


class Guest:
    """The guest, driven from its own hypercalls: script(guest) is a generator that yields commands and
    gets each one's (return register, other register)."""

    def __init__(self, accel, image, work, smp=1):
        from pandare2 import Panda
        from hcall_programs import PROGRAMS
        with open(image) as f:
            img = json.load(f)
        self.arch = img["arch"]
        args = list(img["extra_args"])
        self.le = self.arch not in ("mips", "mips64", "ppc", "ppc64")
        key = self.arch
        if self.arch == "ppc64" and "64le" in args[args.index("-kernel") + 1]:
            key, self.le = "ppc64le", True
        initrd, disk = os.path.join(work, "initrd"), os.path.join(work, "disk.qcow2")
        with open(initrd, "wb") as f:
            f.write(cpio_newc([(d, 0o40755, b"") for d in ("dev", "proc", "sys", "tmp")] +
                              [("init", 0o100755, base64.b64decode(PROGRAMS[key]))]))
        empty_qcow2(disk, 16 << 20)
        args[args.index("-initrd") + 1] = initrd
        args += ["-smp", str(smp), "-serial", "file:" + os.path.join(work, "console.log")]
        self.panda = Panda(generic=dict(arch=self.arch, os=img["os"], prompt=None, qcow=disk, snapshot=None,
                                        default_mem=img["default_mem"], extra_args=args,
                                        disk_device=img.get("disk_device")), accel=accel)
        self.script = None

    def next(self, cpu, req, ret, reg):
        """The guest's (NEXT, 1, req, ret, reg): write its next command, return the code (0: done)."""
        mask = (1 << self.panda.bits) - 1
        try:
            if self.script is None:
                self.script = self.make()
                command = next(self.script)
            else:
                command = self.script.send((ret & mask, reg & mask))
        except StopIteration:
            self.panda.end_analysis()
            return 0
        code, magic, op, a, b, c, n = (tuple(command) + (0,) * 7)[:7]
        data = b"".join(v.to_bytes(8, "little" if self.le else "big") for v in (magic, op, a, b, c, n))
        self.panda.virtual_memory_write(cpu, req, data)
        return code

    def args(self, cpu):
        return [int(self.panda.arch.get_arg(cpu, i, convention="syscall")) for i in range(1, 6)]

    def run(self, make, embedded=False):
        """Run script make() to its end; embedded: the commands go through the embedder, not a handler."""
        self.make = make
        if not embedded:
            @self.panda.hypercall(NEXT)
            def on_next(cpu):
                _, _, req, ret, reg = self.args(cpu)
                self.panda.arch.set_retval(cpu, self.next(cpu, req, ret, reg))
        timer = threading.Timer(TIMEOUT, self.panda.end_analysis)
        timer.daemon = True
        timer.start()
        self.panda.run()
        timer.cancel()


def embedder(panda, magics, answer):
    """An embedding-API consumer for magics, as Penguin's: answer(cpu, nr, args) -> value or None."""
    ffi, lib = panda.ffi, panda.libpanda

    @ffi.callback("panda_guest_hypercall_cb_t")
    def on_hypercall(cpu, nr, a0, a1, a2, a3, a4, a5, ret, opaque):
        value = answer(cpu, nr, (a0, a1, a2, a3, a4))
        if value is None:
            return 1
        ret[0] = value
        return 0

    for m in magics:
        lib.panda_register_guest_hypercall(m)
    lib.panda_set_guest_hypercall_callback(on_hypercall, ffi.NULL)
    return on_hypercall                 # keep alive


def child_calls(g, out):
    panda = g.panda
    seen, before, after = out["seen"], out["before"], out["after"]
    other = OTHER.get(g.arch)
    out["xmm"] = []

    @panda.hypercall(M_RW)
    def rw(cpu):
        seen.append(["rw"] + g.args(cpu))
        addr = g.args(cpu)[2]
        size, order = panda.bits // 8, "little" if g.le else "big"
        out["read"] = int.from_bytes(panda.virtual_memory_read(cpu, addr, size), order)
        panda.virtual_memory_write(cpu, addr, MEM_NEW.to_bytes(size, order))
        panda.arch.set_retval(cpu, 0x600D)
        if g.arch == "x86_64":          # under KVM, state that KVM_SET_REGS doesn't have
            panda.guest.set_reg(cpu, "xmm15", XMM)

    @panda.hypercall(M_REG)
    def reg(cpu):
        seen.append(["reg"] + g.args(cpu))
        if g.arch == "x86_64":
            xmm = panda.cpu_env(cpu).xmm_regs[15]
            out["xmm"].append(bytes(panda.ffi.buffer(panda.ffi.addressof(xmm)))[:16].hex())
        panda.arch.set_retval(cpu, 0x7777)
        if other:
            panda.arch.set_reg(cpu, other, 0x8888)

    @panda.hypercall(M_OBS, observe_only=True)
    def obs(cpu):
        seen.append(["obs"] + g.args(cpu))

    @panda.hypercall([M_LIST, M_OFF])
    def off(cpu):
        magic = g.args(cpu)[0]
        seen.append(["off", magic])
        panda.arch.set_retval(cpu, 0x0FF)

    @panda.hypercall([M_EMB, M_DECL])
    def both(cpu):
        seen.append(["both", g.args(cpu)[0]])
        panda.arch.set_retval(cpu, 0xDEC)

    @panda.cb_guest_hypercall(observe_only=True)
    def on_before(cpu):
        if g.args(cpu)[0] in MAGICS:        # not the kernel's own (Penguin's kernels make some)
            before.append(g.args(cpu)[0])
        return False

    @panda.cb_after_guest_hypercall(observe_only=True)
    def on_after(cpu, hc):
        if hc.nr in MAGICS:
            after.append([int(hc.nr), [int(hc.args[i]) for i in range(4)], int(hc.answerer),
                          bool(hc.handled), int(hc.ret)])

    def answer(cpu, nr, args):
        out["embedder"].append([int(nr)] + [int(a) for a in args[:4]])
        return 0xE3B if nr == M_EMB else None

    out["embedder"] = []
    keep = embedder(panda, [M_EMB, M_DECL], answer)

    def script():
        res = out["results"]
        addr, _ = yield (MEM,)
        res["rw"] = yield CALL, M_RW, OP, addr, B, C
        res["mem"] = yield (MEM,)
        res["reg"] = yield CALL, M_REG, OP, A, B, C
        res["none"] = yield CALL, M_NONE, OP, A, B, C
        res["obs"] = yield CALL, M_OBS, OP, A, B, C
        res["on"] = yield CALL, M_OFF, OP
        res["on_list"] = yield CALL, M_LIST, OP
        panda.disable_hypercall(off)
        res["off"] = yield CALL, M_OFF, OP
        res["off_list"] = yield CALL, M_LIST, OP
        res["emb"] = yield CALL, M_EMB, OP, A, B, C
        res["decl"] = yield CALL, M_DECL, OP, A, B, C
        res["loop"] = yield LOOP, M_REG, OP, 0, 0, 0x7777, 1000
        out["done"] = True
    g.run(script)
    del keep


def child_raise(g, out):
    @g.panda.hypercall(M_RAISE)
    def bad(cpu):
        out["t"] = time.monotonic()
        raise KeyError("from the handler")

    def script():
        yield CALL, M_RAISE, OP
        out["went_on"] = True
    try:
        g.run(script)
        out["raised"] = None
    except KeyError as e:
        out["raised"] = str(e)
        out["took"] = time.monotonic() - out.pop("t")


def child_smp(g, out):
    panda = g.panda
    cpus, stop = {}, threading.Event()

    @panda.hypercall(M_SMP)
    def smp(cpu):
        _, _, t, i, _ = g.args(cpu)
        key = f"{t}:{cpu.cpu_index}"
        cpus[key] = cpus.get(key, 0) + 1
        panda.arch.set_retval(cpu, t * NSMP + i + 1)

    def churn():
        n = 0
        while not stop.is_set():
            magics = list(range(0x52000000 + n % 7, 0x52000000 + n % 7 + 200))
            fn = panda.hypercall(magics)(lambda cpu: None)
            panda.disable_hypercall(fn)
            n += 1
        out["churned"] = n

    def script():
        thread = threading.Thread(target=churn, daemon=True)
        thread.start()
        out["smp"] = yield SMP, M_SMP, OP, 0, 0, 0, NSMP
        stop.set()
        out["done"] = True
    g.run(script)
    out["cpus"] = cpus


def child_bench(g, out):
    """us per call. The commands go through the embedder, so the first two rows also run on an engine
    without PANDA's callbacks under KVM."""
    panda, n, rows = g.panda, 20000, out["rows"]

    def answer(cpu, nr, args):
        if nr == NEXT:
            return g.next(cpu, args[2], args[3], args[4])
        return 0x7777

    def script():
        def timed(name, magic, want):
            best = None
            for _ in range(3):
                t = time.perf_counter()
                wrong, _ = yield LOOP, magic, OP, 0, 0, want, n
                us = (time.perf_counter() - t) / n * 1e6
                best = us if best is None or us < best else best
                out["wrong"] = out.get("wrong", 0) + wrong
            rows[name] = round(best, 2)
        yield from timed("nobody's", M_NONE, M_NONE)
        yield from timed("embedder", M_EMB, 0x7777)
        try:
            @panda.hypercall(M_REG)
            def handler(cpu):
                panda.guest.set_retval(cpu, 0x7777)

            @panda.hypercall(M_RW)
            def slower(cpu):
                panda.arch.set_retval(cpu, 0x7777)
        except NotImplementedError as e:
            out["hypercall"] = str(e)
            return
        yield from timed("@panda.hypercall", M_REG, 0x7777)
        yield from timed("the same through arch.set_retval", M_RW, 0x7777)
        yield from timed("nobody's, hypercaller loaded", M_NONE, M_NONE)
        yield from timed("embedder, hypercaller loaded", M_EMB, 0x7777)
    keep = embedder(panda, [NEXT, M_EMB], answer)
    g.run(script, embedded=True)
    del keep


def child(opt):
    out = dict(seen=[], before=[], after=[], results={}, rows={}, done=False)
    with tempfile.TemporaryDirectory(prefix="hypercall_accel-") as work:
        guest = Guest(opt.accel, opt.image, work, smp=2 if opt.child == "smp" else 1)
        globals()["child_" + opt.child](guest, out)
        out["bits"] = guest.panda.bits
    with open(opt.out, "w") as f:
        json.dump(out, f)


def spawn(what, accel, image):
    """Run a child and return its results, or a string saying how it failed."""
    with tempfile.NamedTemporaryFile(prefix="hypercall_accel-", suffix=".json") as f:
        cmd = [sys.executable, "-u", os.path.abspath(__file__), image, "--accel", accel, "--child", what,
               "--out", f.name]
        try:
            rc = subprocess.run(cmd, timeout=TIMEOUT + 60).returncode
        except subprocess.TimeoutExpired:
            return "timeout"
        return json.load(open(f.name)) if rc == 0 else f"exit status {rc}"


def check_calls(ck, r, arch):
    res, seen = r["results"], r["seen"]
    ck("the guest made every call", r["done"], res)
    if not r["done"]:
        return
    ck("a handler gets the magic and the arguments", ["reg", M_REG, OP, A, B, C] in seen, seen[:3])
    ck("a handler reads guest memory", r.get("read") == MEM_INIT, r.get("read"))
    ck("the guest sees the memory a handler wrote", res["mem"][1] == MEM_NEW, res["mem"])
    ck("the guest sees the return register", res["rw"][0] == 0x600D and res["reg"][0] == 0x7777, res)
    if arch in OTHER:
        ck("the guest sees another register", res["reg"][1] == 0x8888, res["reg"])
        same = 0 if arch == "x86_64" else B
        ck("the other register is left alone otherwise", res["none"][1] == same, res["none"])
    if arch == "x86_64":        # M_RW wrote it; then 1001 calls whose handler wrote only general registers
        ck("a vector register a handler wrote stays", r["xmm"] == [XMM.hex()] * 1001, (len(r["xmm"]), r["xmm"][-1:]))
    ck("a magic nobody handles leaves the return register", res["none"][0] == M_NONE, res["none"])
    ck("observe_only: called, and doesn't answer",
       ["obs", M_OBS, OP, A, B, C] in seen and res["obs"][0] == M_OBS, res["obs"])
    ck("a list of magics", res["on"][0] == res["on_list"][0] == 0xFF, (res["on"], res["on_list"]))
    ck("disable_hypercall", res["off"][0] == M_OFF and res["off_list"][0] == M_LIST and
       sum(s[0] == "off" for s in seen) == 2, (res["off"], res["off_list"]))
    ck("the embedder answers first", res["emb"][0] == 0xE3B and ["both", M_EMB] not in seen, res["emb"])
    ck("the embedder gets the arguments", r["embedder"][:1] == [[M_EMB, M_EMB, OP, A, B]], r["embedder"])
    ck("what the embedder declines reaches the handler", res["decl"][0] == 0xDEC and
       ["both", M_DECL] in seen and len(r["embedder"]) == 2, res["decl"])
    ck("1000 calls in a row", res["loop"][0] == 0, res["loop"])
    after = {a[0]: a for a in r["after"]}
    want = {M_REG: [2, True, 0x7777], M_NONE: [0, False, 0], M_OBS: [0, False, 0], M_EMB: [1, True, 0xE3B],
            M_DECL: [2, True, 0xDEC]}
    ck("after_guest_hypercall: arguments, answerer, answer",
       all(after.get(m, [0] * 5)[2:] == w for m, w in want.items()) and
       after[M_NONE][1] == [M_NONE, OP, A, B], {hex(m): after.get(m) for m in want})
    ck("observers see every call once", r["before"] == [a[0] for a in r["after"]] and
       r["before"].count(M_EMB) == 1 and r["before"].count(M_REG) == 1001,
       (len(r["before"]), len(r["after"])))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--accel", choices=["tcg", "kvm"])
    ap.add_argument("--bench", action="store_true")
    ap.add_argument("--child")
    ap.add_argument("--out")
    opt = ap.parse_args()
    if opt.child:
        return child(opt)
    skip_undeclared(opt.image, PANDA_TEST)
    arch = json.load(open(opt.image))["arch"]
    accels = [opt.accel] if opt.accel else ["tcg"] + (["kvm"] if arch == "x86_64" else [])
    if "kvm" in accels and not os.access("/dev/kvm", os.R_OK | os.W_OK):
        print("SKIP hypercall_accel under KVM: no access to /dev/kvm")
        accels.remove("kvm")
    checks = Checks(arch)
    for accel in accels:
        if opt.bench:
            progress(f"{accel}: bench")
            r = spawn("bench", accel, opt.image)
            checks.check(f"{accel}: bench", isinstance(r, dict) and r["rows"] and not r["wrong"], r)
            print(f"BENCH {arch} {accel}: " + (", ".join(f"{k} {v} us" for k, v in r["rows"].items())
                                               if isinstance(r, dict) else r))
            continue

        def ck(name, ok, detail=""):
            checks.check(f"{accel}: {name}", ok, detail)
        progress(f"{accel}: calls")
        r = spawn("calls", accel, opt.image)
        ck("calls: the run ends", isinstance(r, dict), r)
        if isinstance(r, dict):
            check_calls(ck, r, arch)
        progress(f"{accel}: raise")
        r = spawn("raise", accel, opt.image)
        ck("an exception in a handler ends the run", isinstance(r, dict) and
           r.get("raised") == "'from the handler'" and not r.get("went_on") and r["took"] < 30, r)
        if arch in OTHER:
            progress(f"{accel}: smp")
            r = spawn("smp", accel, opt.image)
            ok = isinstance(r, dict)
            ck("smp: the run ends", ok and r["done"], r)
            if ok and r["done"]:
                ck("smp: every call got its own answer", r["smp"] == [0, 2 * NSMP], r["smp"])
                ck("smp: from two vCPUs", r["cpus"] == {"0:0": NSMP, "1:1": NSMP}, r["cpus"])
                ck("smp: handlers came and went meanwhile", r.get("churned", 0) > 0, r.get("churned"))
    sys.exit(checks.report(f"HYPERCALL_ACCEL {arch}"))


if __name__ == "__main__":
    main()
