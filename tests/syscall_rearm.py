"""Return wants armed and disarmed while every vCPU makes calls: each call entered once the arm
has taken effect gets its return.

Run: panda-python tests/syscall_rearm.py <images>/busybox-<arch>.json [--smp N]

Arming or disarming the engine's returns flushes the translated code and drops the calls pending
at the flush (their returns may have run through code translated before it, unseen). A call
entered after the flush runs only armed code, so its return must be delivered. Each guest task
runs `dd bs=1` (one read, then one write, each returning at once), several at a time so that
every vCPU makes calls. on_all_sys_enter is there throughout; read's return callback is added and
removed every TOGGLE_MS:
- from the main thread (the test's driver): a vCPU's entries after the request take effect from
  its second entry on (the first may still be in a block that began before the request; the
  vCPU leaves it, and runs the flush, before its next block);
- from a vCPU (on_all_sys_enter, at a read's entry, arming; at any entry, disarming): the
  entries after the toggling vCPU's next one (that vCPU runs the flush before any guest code),
  and the call whose entry armed the returns;
- from two vCPUs (pair): one arms at a read's entry and stays in its callback until another vCPU,
  at its own entry, disarms and arms again. The first vCPU ran no guest code since it armed, so
  its call (and the second vCPU's, if a read) must still get its return; then as for a vCPU.
A read counts when its task's next entry comes while the returns are still armed (the read
returned meanwhile). Each such read must have had its return.
"""
import argparse
import os
import sys
import threading
import time

from testlib import Checks, progress
from testmachine import Agent, Machine

PANDA_TEST = dict(area="syscalls", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "riscv32", "loongarch64"], plugins=["syscalls2"], timeout=1800,
                  variants=dict(smp=[2, 4]))

READ = {"x86_64": 0, "aarch64": 63, "riscv32": 63, "loongarch64": 63}
TOGGLE_MS = 20
TASKS, ROUNDS, COUNT = 6, 20, 1000      # per phase: tasks x rounds x dd's COUNT reads
MIN_TOGGLES = 20

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=2)
opt = ap.parse_args()

m = Machine(opt.image, smp=opt.smp)
panda = m.panda()
arch = m.arch
C = Checks(arch)
agent = Agent(panda)

panda.load_plugin("syscalls2", {"load-info": False})
from cffi import FFI
ffi = FFI()
ffi.cdef("bool syscalls2_current_call(void *cpu, uint64_t *id, uint32_t *flags);")
lib = ffi.dlopen(os.path.join(panda.get_plugin_path(), f"libpanda-syscalls2_{arch}-softmmu.so"))
lock = threading.RLock()


def call_id(cpu):
    idp, flp = ffi.new("uint64_t *"), ffi.new("uint32_t *")
    ok = lib.syscalls2_current_call(ffi.cast("void *", int(panda.ffi.cast("uintptr_t", cpu))), idp, flp)
    return idp[0] if ok else None


class State:
    def reset(self, mode):
        self.mode = mode                # "main", "vcpu" or "pair": who toggles
        self.armed, self.gen = False, 0
        self.seen = {}                  # vCPU: entries it made in the generation (main)
        self.waiting = set()            # vCPUs that toggled and have not made their next entry
        self.asked = {}                 # vCPU: the entry it toggled at
        self.arm_calls = set()          # calls whose entry armed the returns
        self.kind = {}                  # call: "armed it", "armed it again" (pair)
        self.pair, self.pair_done, self.pair_event, self.pairs = None, False, None, 0
        self.last = {}                  # task (asid): its read pending (id, gen, counts) or None
        self.returned = set()
        self.due = []                   # (read id, vCPU, gen): must have returned
        self.toggles, self.reads = 0, 0
        self.when = time.monotonic()


S = State()
S.reset("main")


def read_return(cpu, pc, *a):
    i = call_id(cpu)
    with lock:
        S.returned.add(i)


# Each callback pandare2 made stays referenced: disable_ppp lets it go at once, while another vCPU
# may still be about to call it.
keep = []


def arm():
    keep.append(panda.ppp("syscalls2", "on_sys_read_return", name="on_sys_read_return")(read_return))


def disarm():
    panda.disable_ppp("on_sys_read_return")


def all_enter(cpu, pc, no):
    k, asid, i = cpu.cpu_index, panda.current_asid(cpu), call_id(cpu)
    read = no == READ[arch]
    now = time.monotonic()
    with lock:
        prev = S.last.get(asid)
        if prev is not None and prev[1] == S.gen and S.armed and prev[2]:
            S.due.append((prev[0], prev[3], S.gen, S.kind.get(prev[0], "after")))
        if S.armed and S.mode == "main":
            n = S.seen.get(k, 0)
            S.seen[k] = n + 1
            counts = n >= 1
        elif S.armed:
            if k in S.waiting and i != S.asked.get(k):
                S.waiting.discard(k)
            counts = not S.waiting or i in S.arm_calls
        else:
            counts = False
        S.last[asid] = [i, S.gen, counts, k] if read else None
        S.reads += read
        if S.mode == "main" or not S.running:
            return
        if S.pair is not None and not S.pair_done and k != S.pair[0]:
            # another vCPU disarms and arms again while the first is still in its callback
            S.gen += 1
            S.armed = False
            disarm()
            arm()
            S.gen += 1
            S.armed = True
            S.waiting.add(k)
            S.asked[k] = i
            if read:
                S.arm_calls.add(i)
                S.kind[i] = "armed it again"
                S.last[asid] = [i, S.gen, True, k]
            first = S.last.get(S.pair[1])
            if first is not None and first[0] in S.arm_calls:
                first[1] = S.gen
            S.toggles += 1
            S.pair_done = True
            S.pair_event.set()
            return
        if now - S.when < TOGGLE_MS / 1000 or S.pair is not None:
            return
        if not S.armed and read:
            arm()                       # this call's own return is wanted: kept late
            S.gen += 1
            S.armed, S.waiting, S.asked, S.arm_calls = True, {k}, {k: i}, {i}
            S.kind[i] = "armed it"
            S.last[asid] = [i, S.gen, True, k]
            if S.mode == "pair":
                S.pair, S.pair_done, S.pair_event = (k, asid), False, threading.Event()
        elif S.armed:
            S.gen += 1
            S.armed = False
            disarm()
        else:
            return
        S.toggles += 1
        S.when = now
        ev = S.pair_event if S.pair is not None else None
    if ev is not None:
        ev.wait(2)                      # this vCPU stays in its callback meanwhile
        with lock:
            S.pairs += S.pair_done
            S.pair = None


R = {}


def workload(done):
    # literal lists: the only reads are dd's (a shell reading $(seq) blocks on a pipe, and a
    # signal can interrupt and restart its read)
    tasks, rounds = " ".join(map(str, range(TASKS))), " ".join(map(str, range(ROUNDS)))
    cmd = (f"for t in {tasks}; do (for r in {rounds}; do "
           f"dd if=/dev/zero of=/dev/null bs=1 count={COUNT} 2>/dev/null; done) & done; wait")
    done["result"] = agent.run(cmd)


def phase(mode):
    progress(mode)
    with lock:
        S.reset(mode)
        S.running = True
    done = {}
    th = threading.Thread(target=workload, args=(done,))
    th.start()
    while th.is_alive():
        if mode == "main":
            with lock:
                armed = S.armed
            if not armed:
                arm()
                with lock:
                    S.gen += 1
                    S.armed = True
                    S.seen = {}
            else:
                with lock:
                    S.gen += 1
                    S.armed = False
                disarm()
            S.toggles += 1
        th.join(TOGGLE_MS / 1000)
    with lock:
        S.running = False
        if S.armed:
            S.gen += 1
            S.armed = False
            disarm()
        missing = [d for d in S.due if d[0] not in S.returned]
        R[mode] = dict(toggles=S.toggles, pairs=S.pairs, reads=S.reads, due=len(S.due), missing=len(missing),
                       by_vcpu=sorted({d[1] for d in missing}),
                       by_kind={t: sum(d[3] == t for d in missing) for t in {d[3] for d in missing}},
                       first=missing[:5])
    C.check(f"{mode}: the workload ran", done.get("result", (1,))[0] == 0, done.get("result"))
    C.check(f"{mode}: the returns were toggled", S.toggles >= MIN_TOGGLES and
            (mode != "pair" or S.pairs >= MIN_TOGGLES // 2), R[mode])
    C.check(f"{mode}: reads entered with the returns armed were counted", len(S.due) >= 100,
            R[mode])
    C.check(f"{mode}: each call entered after the arm took effect gets its return",
            not missing, R[mode])


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    agent.run("true")
    panda.ppp("syscalls2", "on_all_sys_enter", name="on_all_sys_enter")(all_enter)
    phase("main")
    phase("vcpu")
    phase("pair")
    panda.disable_ppp("on_all_sys_enter")
    panda.end_analysis()


S.running = False
panda.run()
for k, v in R.items():
    print(k, v)
sys.exit(C.report(f"SYSCALL_REARM arch={arch} smp={opt.smp}"))
