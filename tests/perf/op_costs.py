"""What one of each operation costs: a table for finding slow ones and for before/after numbers.

Run: panda-python tests/perf/op_costs.py <images>/busybox-<arch>.json [--full] [--only calls,events] [--json OUT]
(a tests/mkbusybox.py image, x86_64 or aarch64; the guest is a tests/testmachine.py machine)

Under two minutes; --full adds the rr and idle phases and more repeats (about four). Each phase is a child process with a
Panda of its own:
- calls: operations called from Python on the vCPU's thread, in a hypercall handler with the agent's
  process current: registers, memory by size, read_str, OSI (when there is an ISF beside the kernel);
- events: what a callback adds to a guest workload, per event: system calls, address hooks, blocks and
  memory accesses, with a C consumer (a trivial engine function) and a Python one that returns at once;
- state: savevm and loadvm, fast snapshot and restore by dirty pages, injected system calls, and
  panda.dbg's breakpoint stop, step and stopped reads;
- rr: one workload on a plain machine, on a recordable one, recorded and replayed;
- idle: one workload with plugins loaded and nothing subscribed against none loaded, in processes of
  their own that take turns;
- kvm (x86_64 with /dev/kvm): a hypercall round trip and the calls above under KVM, next to a bare
  KVM_RUN exit on this host.

Times are the CPU time of the thread that does the work (its vCPU thread for guest workloads), so other
load on the host does not add its running time, though it still slows caches and SMT siblings. Every
number is the median of the repeats, with the quartiles as its spread, and what is compared takes turns.
A difference inside the spread is no difference. There is no pass mark: wall-clock acceptance is
tests/perf/run.py's.
"""
import argparse
import ctypes
import fcntl
import json
import mmap
import os
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "programs"))
sys.dont_write_bytecode = True

PANDA_TEST = dict(area="perf", tier="bench", fixture="testmachine", arches=["x86_64", "aarch64"],
                  plugins=["hooks", "syscalls2", "osi", "osi_isf"], timeout=1200)

PHASES = ("calls", "events", "state", "rr", "idle", "kvm")
QUICK = ("calls", "events", "state", "kvm")     # without --full
COMPUTE = "head -c 150000 /dev/zero | md5sum"
MIX = "dd if=/dev/zero of=/dev/null bs=1 count=20000 2>/dev/null; head -c 1500000 /dev/zero | md5sum; ls -l /bin | sort | md5sum"
RETREG = {"x86_64": "RAX", "aarch64": "X0"}
READ_FN = {"x86_64": "__x64_sys_read", "aarch64": "__arm64_sys_read"}


def spread(values):
    """(median, lower quartile, upper quartile)"""
    if len(values) < 2:
        return values[0], values[0], values[0]
    q = statistics.quantiles(values, n=4, method="inclusive")
    return q[1], q[0], q[2]


class Table:
    """The rows of one child: name -> (unit, median, lower, upper, repeats, note)."""

    def __init__(self):
        self.rows = []

    def add(self, name, values, unit="us", note=""):
        self.rows.append([name, unit, *spread(values), len(values), note])

    def skip(self, name, why):
        self.rows.append([name, "", None, None, None, 0, why])


def loop_cost(fn, repeats=9, target_ns=4_000_000):
    """us per call of fn(), a repeat being about target_ns of calls; the empty loop taken off."""
    clock, n = time.thread_time_ns, 1
    while True:
        t = clock()
        for _ in range(n):
            fn()
        d = clock() - t
        if d > target_ns // 4 or n >= 1 << 16:
            break
        n *= 2
    n = max(3, int(n * target_ns / max(d, 1)))
    out = []
    for _ in range(repeats):
        t = clock()
        for _ in range(n):
            pass
        empty = clock() - t
        t = clock()
        for _ in range(n):
            fn()
        out.append((clock() - t - empty) / n / 1000)
    return out


def isf_of(image):
    args = image["extra_args"]
    kernel = args[args.index("-kernel") + 1]
    path = os.path.join(os.path.dirname(kernel), f"cosi.{os.path.basename(kernel).rsplit('.', 1)[1]}.json.xz")
    return path if os.path.isfile(path) else None


def timed_agent(panda):
    """A testmachine Agent that takes the vCPU thread's CPU time from handing a command to its
    answer (.cpu_ns), and runs .job(cpu, buffer address) once in its poll hypercall."""
    from testmachine import HC_POLL, HC_REPLY, Agent

    class Timed(Agent):
        job, job_error, cpu_ns, started = None, None, 0, 0

        def _hypercall(self, cpu):
            op, addr = (panda.arch.get_arg(cpu, i, convention="syscall") for i in (2, 3))
            if op == HC_REPLY:
                self.cpu_ns = time.thread_time_ns() - self.started
            if op == HC_POLL and self.job is not None:
                job, self.job = self.job, None
                try:
                    job(cpu, addr)
                except Exception as e:  # noqa: BLE001 - raised again by on_vcpu()
                    self.job_error = e
                self.job_done.set()
            waiting = self.pending is not None
            super()._hypercall(cpu)
            if waiting and self.pending is None:
                self.started = time.thread_time_ns()

        def on_vcpu(self, job, timeout=300):
            self.job_done, self.job_error = threading.Event(), None
            self.job = job
            if not self.job_done.wait(timeout):
                raise TimeoutError("the agent didn't poll")
            if self.job_error:
                raise self.job_error

        def cpu_us(self, cmd):
            code, out = self.run(cmd)
            if code:
                raise RuntimeError(f"{cmd!r}: status {code}: {out[-300:]}")
            return self.cpu_ns / 1000

    return Timed(panda)


def drive(panda, body):
    """Run body() on the blocking thread, then end; its exception is raised here."""
    failed = []

    @panda.queue_blocking
    def main():
        try:
            body()
        except BaseException as e:  # noqa: BLE001 - raised again below
            failed.append(e)
        finally:
            panda.end_analysis()
    panda.run()
    if failed:
        raise failed[0]


def call_rows(panda, table, cpu, addr, prefix=""):
    """The operations of the calls phase at guest user address addr, 128 KiB readable and writable."""
    arch, guest = panda.arch, panda.guest
    reg = RETREG[panda.arch_name]
    num, size = guest.reg_lookup(cpu, reg.lower())
    raw = (7).to_bytes(size, "little")
    phys = panda.virt_to_phys(cpu, addr)

    def row(name, fn):
        table.add(prefix + name, loop_cost(fn))
    row("arch.get_reg(name)", lambda: arch.get_reg(cpu, reg))
    row("arch.get_pc", lambda: arch.get_pc(cpu))
    row("arch.get_arg(1, syscall)", lambda: arch.get_arg(cpu, 1, convention="syscall"))
    row("arch.set_reg(name)", lambda: arch.set_reg(cpu, reg, 7))
    row("arch.set_retval", lambda: arch.set_retval(cpu, 7))
    row("guest.set_retval", lambda: guest.set_retval(cpu, 7))
    row("guest.set_reg(name)", lambda: guest.set_reg(cpu, reg.lower(), 7))
    row("guest.set_reg(number)", lambda: guest.set_reg(cpu, num, raw))
    env = guest.env(cpu)
    regs = "regs" if panda.arch_name == "x86_64" else "xregs"
    row(f"guest.env(cpu).{regs}[0] read", lambda: getattr(env, regs)[0])
    for n in (8, 64, 4096, 65536):
        row(f"virtual_memory_read {n}", lambda n=n: panda.virtual_memory_read(cpu, addr, n))
    row("virtual_memory_read 8 fmt=int", lambda: panda.virtual_memory_read(cpu, addr, 8, fmt="int"))
    row("virtual_memory_read unmapped", lambda: unmapped(panda, cpu))
    for n in (8, 4096):
        row(f"physical_memory_read {n}", lambda n=n: panda.physical_memory_read(phys, n))
    for n in (8, 4096):
        data = b"\1" * n
        row(f"virtual_memory_write {n}", lambda data=data: panda.virtual_memory_write(cpu, addr, data))
        row(f"physical_memory_write {n}", lambda data=data: panda.physical_memory_write(phys, data))
        row(f"guest.write_virt {n}", lambda data=data: guest.write_virt(cpu, addr, data))
    row("virt_to_phys", lambda: panda.virt_to_phys(cpu, addr))
    for n in (16, 1000):
        panda.virtual_memory_write(cpu, addr, b"a" * n + b"\0")
        row(f"read_str {n}", lambda: panda.read_str(cpu, addr))
        row(f"read_str {n} max_length", lambda: panda.read_str(cpu, addr, 4096))


def unmapped(panda, cpu):
    try:
        panda.virtual_memory_read(cpu, 0x10, 8)
    except ValueError:
        return
    raise RuntimeError("address 0x10 is mapped")


def child_calls(opt, table):
    from testmachine import Machine
    m = Machine(opt.image)
    isf = isf_of(m.image)
    panda = m.panda()
    agent = timed_agent(panda)
    if isf:
        panda.load_plugin("osi", {"disable-autoload": "true"})
        panda.load_plugin("osi_isf", {"isf": isf})

    def body():
        m.revert(panda, agent)
        agent.on_vcpu(lambda cpu, addr: call_rows(panda, table, cpu, addr))
        if not isf:
            return table.skip("osi", "no ISF beside the kernel")
        agent.run("ls -l /proc | wc -l")        # osi_isf finds the kernel at a task switch
        agent.on_vcpu(osi)

    def osi(cpu, addr):
        def row(name, fn, note=""):
            table.add(name, loop_cost(fn), note=note)
        nprocs, nmaps = len(list(panda.get_processes(cpu))), len(list(panda.get_mappings(cpu)))
        row("get_current_process", lambda: panda.get_current_process(cpu))
        row("get_process_name", lambda: panda.get_process_name(cpu))
        row("get_processes, all read", lambda: [p.pid for p in panda.get_processes(cpu)], f"{nprocs} processes")
        row("get_processes_dict", lambda: panda.get_processes_dict(cpu), f"{nprocs} processes")
        row("get_mappings, all read", lambda: [x.base for x in panda.get_mappings(cpu)], f"{nmaps} mappings")
        row("get_mapping_by_addr", lambda: panda.get_mapping_by_addr(cpu, addr), f"{nmaps} mappings")
    drive(panda, body)


def child_events(opt, table):
    from testmachine import Machine
    m = Machine(opt.image)
    panda = m.panda()
    agent = timed_agent(panda)
    ffi, lib = panda.ffi, panda.libpanda
    # A C consumer that needs no compiler: the callbacks' first argument is the vCPU, and the ABI lets a
    # function ignore the rest.
    noop = ffi.addressof(lib, "panda_in_kernel_external")

    reads = 20000 if opt.full else 5000     # dd's one-byte reads (and writes)
    syscalls = f"dd if=/dev/zero of=/dev/null bs=1 count={reads} 2>/dev/null"

    def per_event(name, cmd, on, off, ev, rounds=5 if opt.full else 3):
        """The vCPU time on() adds to cmd, per event, taking turns with off(). A run before each
        timed one translates the code again, which on() and off() may have dropped."""
        diffs, base = [], []
        for _ in range(rounds):
            agent.cpu_us(cmd)
            a = agent.cpu_us(cmd)
            on()
            agent.cpu_us(cmd)
            b = agent.cpu_us(cmd)
            off()
            base.append(a)
            diffs.append(b - a)
        noise = (spread(base)[2] - spread(base)[1]) / ev * 1000
        table.add(name, [d / ev * 1000 for d in diffs], "ns", f"{ev:.0f} events; base spread {noise:.0f} ns")

    def body():
        m.revert(panda, agent)
        _, out = agent.run(f"grep ' {READ_FN[panda.arch_name]}$' /proc/kallsyms")
        entry = int(out.split()[0], 16)
        agent.cpu_us(MIX)       # translate, and fill the page cache

        ids, keep, py = [], [], {}

        def hook_c():
            h = ffi.new("struct hook *", dict(addr=entry, asid=0, enabled=True))
            h.cb, h.km = ffi.cast("hook_func_t", noop), lib.MODE_ANY
            ids[:] = [panda.plugins["hooks"].add_hook_id(h)]
            keep.append(h)
        per_event("hook, C", syscalls, hook_c,
                  lambda: panda.plugins["hooks"].remove_hook(ids[0]), reads)

        def hook_py():
            @panda.hook(entry)
            def hit(cpu, tb, h):
                pass
            py["hook"] = hit
        per_event("hook, Python", syscalls, hook_py, lambda: py["hook"].delete(), reads)

        s2 = panda.plugins["syscalls2"]
        for attr in ("on_all_sys_enter", "on_all_sys_return"):
            fn = ffi.cast(attr + "_t", noop)
            per_event(f"syscalls2 {attr}, C", syscalls, lambda: getattr(s2, "ppp_add_cb_" + attr)(fn),
                      lambda: getattr(s2, "ppp_remove_cb_" + attr)(fn), 2 * reads)

            def on(attr=attr):
                panda.ppp("syscalls2", attr, name="bench_sys")(lambda cpu, pc, nr: None)
            per_event(f"syscalls2 {attr}, Python", syscalls, on, lambda: panda.disable_ppp("bench_sys"),
                      2 * reads)

        for kind, fun in (("start_block_exec", lambda cpu, tb: None),
                          ("virt_mem_after_read", lambda cpu, pc, addr, size, buf: None),
                          ("phys_mem_after_read", lambda cpu, pc, addr, size, buf: None)):
            n = [0]

            def count(*a, n=n):
                n[0] += 1
            register = getattr(panda, "cb_" + kind)
            register(name="bench")(count)
            agent.cpu_us(COMPUTE)
            panda.delete_callback("bench")
            c = ffi.cast(panda._cb_ftypes[kind], noop)
            off = lambda: panda.delete_callback("bench")  # noqa: E731
            per_event(f"{kind}, C", COMPUTE,
                      lambda: panda.register_callback(getattr(panda.callback, kind), c, "bench"), off, n[0])
            per_event(f"{kind}, Python", COMPUTE, lambda: register(name="bench")(fun), off, n[0], rounds=3)

    panda.load_plugin("hooks")
    panda.load_plugin("syscalls2", {"load-info": False})
    drive(panda, body)


def child_state(opt, table):
    from pandare2.inject import syscall
    from testmachine import Machine
    m = Machine(opt.image)
    panda = m.panda()
    agent = timed_agent(panda)
    ffi, lib = panda.ffi, panda.libpanda
    panda.load_plugin("hooks")
    panda.load_plugin("syscalls2", {"load-info": False})
    ram = {"x86_64": 0, "aarch64": 0x40000000}[panda.arch_name] + (256 << 20)

    def on_main(fn):
        """Stop the VM, run fn on the main loop, continue."""
        done, box = threading.Event(), {}

        def run():
            try:
                box["r"] = fn()
            except Exception as e:  # noqa: BLE001 - raised again below
                box["e"] = e
            lib.panda_cont()
            done.set()
        panda.vm_stop()
        panda.queue_main_loop_wait_fn(run)
        if not done.wait(120):
            raise TimeoutError("the main loop didn't run it")
        if "e" in box:
            raise box["e"]
        return box["r"]

    def cpu_ms(fn):
        def run():
            t = time.process_time_ns()
            if fn() not in (0, None):
                raise RuntimeError(f"{fn} failed")
            return (time.process_time_ns() - t) / 1e6
        return on_main(run)

    def body():
        m.revert(panda, agent)
        name = ffi.new("char[]", b"bench")
        table.add("savevm", [cpu_ms(lambda: lib.panda_snap(name)) for _ in range(3)], "ms", "512 MiB guest")
        table.add("loadvm", [cpu_ms(lambda: lib.panda_revert(name)) for _ in range(3)], "ms")
        table.add("panda_fast_snap, first", [cpu_ms(lib.panda_fast_snap)], "ms")
        table.add("panda_fast_snap, again", [cpu_ms(lib.panda_fast_snap) for _ in range(5)], "ms")
        for pages in (0, 100, 1000, 10000):
            def dirty_and_restore(pages=pages):
                for i in range(pages):
                    panda.physical_memory_write(ram + i * 4096, b"\x5a")
                t = time.thread_time_ns()
                if lib.panda_fast_restore() != 0:
                    raise RuntimeError("panda_fast_restore failed")
                return (time.thread_time_ns() - t) / 1e6
            on_main(dirty_and_restore)
            info = []

            def one():
                r = dirty_and_restore()
                info.append(ffi.string(lib.panda_fast_info()).decode())
                return r
            values = [on_main(one) for _ in range(7)]
            got = dict(kv.split("=", 1) for kv in info[-1].split())
            table.add(f"panda_fast_restore, {pages} dirty", values, "ms",
                      f"copied {got.get('last_pages')} pages, RAM+devices {got.get('last_us')} us")
        on_main(lib.panda_fast_delete)
        m.revert(panda, agent)
        inject()
        debugger()

    def inject():
        # a session in the agent's shell: getppid over and over, borrowed at its nanosleep
        calls, times = 2000, []

        def session(ctx):
            for _ in range(7):
                t = time.thread_time_ns()
                for _ in range(calls // 10):
                    yield syscall("getppid")
                times.append((time.thread_time_ns() - t) / (calls // 10) / 1000)
        s = panda.inject.coopt(("nanosleep", "clock_nanosleep"), session)
        agent.run("sleep 1")
        s.result(60)
        table.add("injected getppid", times)

    def debugger():
        _, out = agent.run(f"grep ' {READ_FN[panda.arch_name]}$' /proc/kallsyms")
        entry = int(out.split()[0], 16)
        dbg, stops, steps = panda.dbg, [], []
        bp = dbg.breakpoint(entry)
        t = threading.Thread(target=lambda: agent.run(
            "dd if=/dev/zero of=/dev/null bs=1 count=40 2>/dev/null"), daemon=True)
        t.start()
        stop = dbg.wait(30)
        for _ in range(20):
            a = time.perf_counter_ns()
            dbg.cont()
            stop = dbg.wait(30)
            stops.append((time.perf_counter_ns() - a) / 1000)
        if stop is None:
            raise RuntimeError("the breakpoint didn't stop the guest")
        for _ in range(20):
            a = time.perf_counter_ns()
            dbg.step()
            steps.append((time.perf_counter_ns() - a) / 1000)
        table.add("dbg: continue to a breakpoint", stops, note="wall time")
        table.add("dbg: step", steps, note="wall time")
        bp.delete()
        dbg.cont()
        t.join(60)
    drive(panda, body)


def workload(opt, table, plugins=(), **kwargs):
    """MIX's vCPU time on a machine with these plugins loaded, after one run to translate it."""
    from testmachine import Machine
    m = Machine(opt.image)
    panda = m.panda(**kwargs)
    agent = timed_agent(panda)
    for name in plugins:
        args = {}
        if name == "osi":
            args = {"disable-autoload": "true"}
        elif name == "osi_isf":
            args = {"isf": isf_of(m.image)}
        elif name == "syscalls2":
            args = {"load-info": False}
        panda.load_plugin(name, args)

    def body():
        m.revert(panda, agent)
        agent.cpu_us(MIX)
        table.add("workload", [agent.cpu_us(MIX) / 1000 for _ in range(3)], "ms")
    drive(panda, body)


def child_plain(opt, table):
    workload(opt, table)


def child_loaded(opt, table):
    workload(opt, table, ("hooks", "hypercaller", "osi", "osi_isf", "syscalls2"))


def child_recordable(opt, table):
    workload(opt, table, capabilities=["record"])


def child_record(opt, table):
    from pandare2 import Panda
    from testmachine import Machine
    m = Machine(opt.image)
    qcow = os.path.join(opt.work, "machine.qcow2")
    shutil.copy(m.snapshot, qcow)
    panda = Panda(generic=m.generic(qcow, os.path.join(opt.work, "record.log")), capabilities=["record"])
    agent = timed_agent(panda)

    def body():
        m.revert(panda, agent)
        agent.cpu_us(MIX)
        panda.record(os.path.join(opt.work, "bench"))
        panda.wait_rr("record")
        table.add("workload", [agent.cpu_us(MIX) / 1000 for _ in range(3)], "ms")
        panda.end_record()
        panda.wait_rr("off")
    drive(panda, body)


def child_replay(opt, table):
    from pandare2 import Panda
    from testmachine import HC_POLL, HC_REPLY, MAGIC_AGENT, Machine
    m = Machine(opt.image)
    panda = Panda(generic=m.generic(os.path.join(opt.work, "machine.qcow2"),
                                    os.path.join(opt.work, "replay.log")))
    began, times = [None], []

    @panda.cb_after_guest_hypercall(observe_only=True)
    def seen(cpu, hc):
        if hc.nr != MAGIC_AGENT:
            return
        if hc.args[1] == HC_POLL and hc.ret:
            began[0] = time.thread_time_ns()
        elif hc.args[1] == HC_REPLY and began[0]:
            times.append((time.thread_time_ns() - began[0]) / 1e6)
    panda.run_replay(os.path.join(opt.work, "bench"))
    if not times:
        raise RuntimeError("the replay had no command of the agent's")
    table.add("workload", times, "ms")


def bare_exits(table):
    """A KVM_RUN round trip with no VMM work: a guest of two instructions that writes to port 0x88."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long]
    kvm = os.open("/dev/kvm", os.O_RDWR)
    vm = fcntl.ioctl(kvm, 0xAE01, 0)
    mem = libc.mmap(None, 4096, 3, 0x21, -1, 0)
    ctypes.memmove(mem, b"\x66\xe7\x88\xeb\xfb", 5)     # l: out %eax, $0x88; jmp l
    fcntl.ioctl(vm, 0x4020AE46, struct.pack("<IIQQQ", 0, 0, 0x1000, 4096, mem))
    cpu = fcntl.ioctl(vm, 0xAE41, 0)
    run = mmap.mmap(cpu, fcntl.ioctl(kvm, 0xAE04, 0))
    sregs = bytearray(312)
    fcntl.ioctl(cpu, 0x8138AE83, sregs)
    sregs[0:16] = struct.pack("<QIHBB", 0, 0xffff, 0, sregs[14], sregs[15])   # cs base and selector 0
    fcntl.ioctl(cpu, 0x4138AE84, bytes(sregs))
    fcntl.ioctl(cpu, 0x4090AE82, struct.pack("<18Q", *[0] * 16, 0x1000, 2))
    ioctl = libc.ioctl
    ioctl(cpu, 0xAE80, 0)
    reason = struct.unpack_from("<I", run, 8)[0]
    if reason != 2:
        raise RuntimeError(f"KVM exit reason {reason}, not I/O")
    table.add("KVM: a bare KVM_RUN exit", loop_cost(lambda: ioctl(cpu, 0xAE80, 0)),
              note="this host's floor for a hypercall")


def hypercalls(opt, table, accel, prefix):
    """hcall.c's hypercall loop; the vCPU thread's time between two of its own commands."""
    import hypercall_accel as ha
    with tempfile.TemporaryDirectory(prefix="op_costs-") as work:
        g = ha.Guest(accel, opt.image, work)
        panda, n = g.panda, 5000
        ready = []

        def answer(cpu, nr, args):
            if nr == ha.NEXT:
                ready.append(time.thread_time_ns())
                code = g.next(cpu, args[2], args[3], args[4])
                ready.append(time.thread_time_ns())
                return code
            return 0x7777

        def script():
            def timed(name, magic, want):
                us = []
                for _ in range(7):
                    wrong, _ = yield ha.LOOP, magic, ha.OP, 0, 0, want, n
                    us.append((ready[-1] - ready[-2]) / n / 1000)
                    if wrong:
                        raise RuntimeError(f"{name}: {wrong} wrong answers")
                table.add(f"{prefix}hypercall, {name}", us)
            yield from timed("nobody wants it", ha.M_NONE, ha.M_NONE)
            yield from timed("embedder answers (Python)", ha.M_EMB, 0x7777)

            @panda.hypercall(ha.M_REG)
            def handler(cpu):
                panda.guest.set_retval(cpu, 0x7777)

            @panda.hypercall(ha.M_RW)
            def by_arch(cpu):
                panda.arch.set_retval(cpu, 0x7777)
            yield from timed("@panda.hypercall, guest.set_retval", ha.M_REG, 0x7777)
            yield from timed("@panda.hypercall, arch.set_retval", ha.M_RW, 0x7777)
        keep = ha.embedder(panda, [ha.NEXT, ha.M_EMB], answer)
        g.run(script, embedded=True)
        del keep


def child_hypercalls(opt, table):
    hypercalls(opt, table, "tcg", "")


def child_kvm(opt, table):
    bare_exits(table)
    hypercalls(opt, table, "kvm", "KVM: ")


def spawn(opt, child, work):
    out = os.path.join(work, child + ".json")
    log = os.path.join(work, child + ".log")
    with open(log, "w") as f:
        rc = subprocess.run([sys.executable, "-u", os.path.abspath(__file__), opt.image, "--child", child,
                             "--work", work, "--out", out] + ["--full"] * opt.full, stdout=f, stderr=subprocess.STDOUT,
                            timeout=600).returncode
    rows = []
    if os.path.isfile(out):
        with open(out) as f:
            rows = json.load(f)
    if rc:
        with open(log, errors="replace") as f:
            tail = f.read()[-1500:]
        print(f"op_costs: {child} failed ({rc}):\n{tail}", file=sys.stderr, flush=True)
    return rows, rc


def show(rows):
    for name, unit, mid, lo, hi, n, note in rows:
        if mid is None:
            print(f"{name:44} skipped: {note}", flush=True)
        else:
            print(f"{name:44} {mid:10.3f} {unit:2} [{lo:.3f} .. {hi:.3f}] n={n}{'  ' + note if note else ''}",
                  flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--only", help="phases, comma-separated")
    ap.add_argument("--full", action="store_true", help="every phase, and more repeats of events")
    ap.add_argument("--json", help="write the rows here too")
    ap.add_argument("--rounds", type=int, default=3, help="turns of the phases that compare processes")
    ap.add_argument("--child", help=argparse.SUPPRESS)
    ap.add_argument("--work", help=argparse.SUPPRESS)
    ap.add_argument("--out", help=argparse.SUPPRESS)
    opt = ap.parse_args()
    if opt.child:
        table = Table()
        try:
            globals()["child_" + opt.child](opt, table)
        finally:
            with open(opt.out, "w") as f:
                json.dump(table.rows, f)
        return
    phases = opt.only.split(",") if opt.only else PHASES if opt.full else QUICK
    if set(phases) - set(PHASES):
        ap.error(f"phases: {', '.join(PHASES)}")
    with open(opt.image) as f:
        arch = json.load(f)["arch"]
    failed, rows = False, []
    print(f"op_costs: {arch}, load {os.getloadavg()[0]:.0f}, median [quartiles] of n", flush=True)
    with tempfile.TemporaryDirectory(prefix="op_costs-") as work:
        def take(child):
            nonlocal failed
            got, rc = spawn(opt, child, work)
            failed |= bool(rc)
            return got

        def turns(kinds):
            """Children that run the same workload, taking turns; each row's ratio to the first."""
            nonlocal rows
            seen = {k: [] for k in kinds}
            for _ in range(opt.rounds):
                for k in kinds:
                    for r in take(k):
                        seen[k].append(r[2])
            table = Table()
            base = spread(seen[next(iter(kinds))])[0] if seen[next(iter(kinds))] else None
            for k, title in kinds.items():
                if seen[k]:
                    table.add(title, seen[k], "ms", f"x{spread(seen[k])[0] / base:.3f}" if base else "")
            show(table.rows)
            rows += table.rows
        for phase in phases:
            if phase == "rr":
                turns(dict(plain="workload, plain machine", recordable="workload, recordable machine",
                           record="workload, recording", replay="workload, replaying"))
            elif phase == "idle":
                turns(dict(plain="workload, no plugins", loaded="workload, 5 plugins, nothing subscribed"))
            elif phase == "kvm" and (arch != "x86_64" or not os.access("/dev/kvm", os.R_OK | os.W_OK)):
                print("kvm: skipped (x86_64 with /dev/kvm only)")
            else:
                got = take(phase)
                if phase == "calls":
                    got = take("hypercalls") + got
                show(got)
                rows += got
    if opt.json:
        with open(opt.json, "w") as f:
            json.dump(dict(arch=arch, rows=rows), f, indent=1)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
