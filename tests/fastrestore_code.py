"""panda_fast_restore drops the translated code of the pages it changes, and only those.

Run: panda-python tests/fastrestore_code.py <busybox-<arch>.json> [--smp N]

Fast restores keep the translation cache (no full flush), so a block translated after the snapshot
from code that the restore puts back must not run again. On a test machine, for each restore path
(dirty: the pages written since the snapshot; full: all RAM, after a savevm made the dirty bitmap
untrustworthy):
- self-modifying code: tests/programs/smc_<arch>.S calls fn (returns 1) and makes hypercall 1,
  where the host takes a fast snapshot. It then patches fn in place (the same physical page: it
  wrote the page before the snapshot, so the copy-on-write happened earlier), calls it (returns 2:
  translated from the patched code) and makes hypercall 2, where the host restores. Back at the
  snapshot the host sets go to 2, and the program calls fn again: it must return 1.
- a binary reloaded in place: /tmp/rl (fn returns 1, its exit status) runs; the host takes a fast
  snapshot; the guest overwrites /tmp/rl in place (dd conv=notrunc: the same page-cache pages)
  with a copy whose fn returns 2 and runs it (status 2); the host restores; /tmp/rl must exit 1.
The restore must also keep the rest of the cache: right after a restore, the run of an unchanged
workload translates far fewer blocks than its first run did, and the TB flush count doesn't move.
"""
import argparse
import base64
import os
import re
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "programs"))
from smc_programs import PROGRAMS  # noqa: E402
from testmachine import Agent, Machine  # noqa: E402

PANDA_TEST = dict(area="snapshot", tier="guest", fixture="testmachine", arches=["x86_64", "aarch64"],
                  variants=dict(smp=[1, 2]), timeout=900)

MAGIC = 0x50616e64
# fn: x86_64 `mov eax, N; ret`; aarch64 `movz w0, #N; ret`
FN = {"x86_64": (b"\xb8\x01\x00\x00\x00\xc3", b"\xb8\x02\x00\x00\x00\xc3"),
      "aarch64": (b"\x20\x00\x80\x52\xc0\x03\x5f\xd6", b"\x40\x00\x80\x52\xc0\x03\x5f\xd6")}
WORK = "ls -l /bin > /dev/null; echo hello | md5sum; seq 1 500 | sort -r | uniq | wc -l"
MODES = ("dirty", "full")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--smp", type=int, default=1)
    opt = ap.parse_args()
    m = Machine(opt.image, smp=opt.smp)
    panda = m.panda()
    agent = Agent(panda)
    lib = panda.libpanda
    arch = panda.arch_name
    prog = base64.b64decode(PROGRAMS[arch])
    one, two = FN[arch]
    assert prog.count(one) == 1, "fn's bytes are not unique in the program"
    rl2 = prog.replace(one, two)
    st = {"smc": None, "err": None, "translated": 0}
    results = {}

    @panda.cb_before_block_translate
    def translated(cpu, pc):
        st["translated"] += 1

    def info():
        return dict(kv.split("=", 1) for kv in panda.ffi.string(lib.panda_fast_info()).decode().split())

    def flushes():
        return int(re.search(r"TB flush count\s+(\d+)", panda.run_monitor_cmd("info jit")).group(1))

    def restore(mode):
        """Main loop, VM stopped: a fast restore through the given path."""
        if mode == "full" and lib.panda_snap(panda.ffi.new("char[]", b"fcsave")) != 0:
            raise RuntimeError("panda_snap failed")
        if lib.panda_fast_restore() != 0:
            raise RuntimeError("panda_fast_restore failed")
        got = info()["last_mode"]
        if got != mode:
            raise RuntimeError(f"the restore took the {got} path, not {mode}")

    def on_main(fn):
        """From the blocking thread: stop, run fn on the main loop, continue; fn's exception re-raised."""
        ev, box = threading.Event(), {}

        def run():
            try:
                fn()
            except Exception as e:  # noqa: BLE001 - re-raised in the caller
                box["e"] = e
            lib.panda_cont()
            ev.set()
        panda.vm_stop()
        panda.queue_main_loop_wait_fn(run)
        if not ev.wait(120):
            raise TimeoutError("the main loop didn't run the restore")
        if "e" in box:
            raise box["e"]

    @panda.hypercall(MAGIC)
    def smc_hypercall(cpu):
        s = st["smc"]
        if s is None:
            return
        op = panda.arch.get_arg(cpu, 2, convention="syscall")
        val = panda.arch.get_arg(cpu, 4, convention="syscall") & 0xffffffff
        s["hc"].append((op, val))
        if op == 1 and "go" not in s:
            s["go"] = panda.virt_to_phys(cpu, panda.arch.get_arg(cpu, 3, convention="syscall"))

            def snap():
                if lib.panda_fast_snap() != 0:
                    st["err"] = "panda_fast_snap failed"
                panda.physical_memory_write(s["go"], b"\x01")
                lib.panda_cont()
            panda.vm_stop()
            panda.queue_main_loop_wait_fn(snap)
        elif op == 2 and not s["restored"]:
            s["restored"] = True

            def back():
                try:
                    restore(s["mode"])
                    panda.physical_memory_write(s["go"], b"\x02")   # the snapshot has go == 0
                except Exception as e:  # noqa: BLE001 - reported as a failed check
                    st["err"] = f"smc {s['mode']}: {e!r}"
                lib.panda_cont()
            panda.vm_stop()
            panda.queue_main_loop_wait_fn(back)

    @panda.queue_blocking
    def drive():
        try:
            m.revert(panda, agent)
            agent.put("/tmp/smc", prog)
            agent.put("/tmp/rl1", prog)
            agent.put("/tmp/rl2", rl2)
            for mode in MODES:
                # self-modifying code
                st["smc"] = {"mode": mode, "hc": [], "restored": False}
                code, out = agent.run("/tmp/smc", timeout=120)
                results[f"smc {mode}"] = (code, st["smc"]["hc"])
                st["smc"] = None
                # a binary reloaded in place
                r = {}
                agent.run("cp /tmp/rl1 /tmp/rl")
                r["before"] = [agent.run("/tmp/rl x")[0] for _ in range(2)]
                on_main(lib.panda_fast_snap)
                r["changed"] = agent.run("dd if=/tmp/rl2 of=/tmp/rl conv=notrunc 2>/dev/null; "
                                         "/tmp/rl x")[0]
                on_main(lambda: restore(mode))
                r["after"] = agent.run("/tmp/rl x")[0]
                r["file"] = agent.run("cmp -s /tmp/rl /tmp/rl1")[0]
                results[f"reload {mode}"] = r
            # the cache survives a restore: an unchanged workload translates little after one
            on_main(lib.panda_fast_snap)
            t0 = st["translated"]
            agent.run(WORK)
            first = st["translated"] - t0
            f0 = flushes()
            on_main(lambda: restore("dirty"))
            t0 = st["translated"]
            agent.run(WORK)
            results["cache"] = (first, st["translated"] - t0, flushes() - f0)
        except Exception as e:  # noqa: BLE001 - reported as a failed check
            import traceback
            traceback.print_exc()
            st["err"] = repr(e)
        panda.end_analysis()

    panda.run()

    ok = True

    def check(name, cond):
        nonlocal ok
        ok &= bool(cond)
        print(f"  {'PASS' if cond else 'FAIL'} {name}")

    print(f"FASTCODE {arch} smp={opt.smp} {results} err={st['err']}")
    check("no error", st["err"] is None)
    for mode in MODES:
        code, hc = results.get(f"smc {mode}", (None, []))
        check(f"smc, {mode} restore: fn returned 1, patched 2, after the restore 1 (the original "
              "code, not the block translated from the patch)", code == 0 and hc == [(1, 1), (2, 2), (3, 1)])
        r = results.get(f"reload {mode}", {})
        check(f"reloaded binary, {mode} restore: exit 1, 2 after the reload, 1 after the restore",
              r.get("before") == [1, 1] and r.get("changed") == 2 and r.get("after") == 1
              and r.get("file") == 0)
    first, again, fl = results.get("cache", (0, 0, 1))
    check(f"a restore keeps the cache: the workload translated {first} blocks, {again} after a "
          f"restore, with {fl} TB flushes", fl == 0 and again * 4 < first)
    print("FASTCODE", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
