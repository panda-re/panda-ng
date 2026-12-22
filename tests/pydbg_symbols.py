"""panda.dbg's symbols, backtraces and source lines: dbg.symbols, dbg.bt(), breakpoints by name.

Run: panda-python tests/pydbg_symbols.py <dir>/busybox-<arch>.json [--smp N] [--isf ISF] [--gdb GDB]
(an image from tests/mkbusybox.py; the machine is tests/testmachine.py's)

tests/programs/frames.c is a PIE that maps a shared library and is called back from it, built without
frame pointers. The guest gets both without symbols and debug information; the host has them whole.
- lazy: nothing is loaded before the first question, osi_isf included;
- in the kernel, at __<arch>_sys_read called by the program: the backtrace goes through the system
  call into the program and to its first function; the kernel part is the one that the kernel gives for
  itself (/proc/self/stack, at the function that makes it); at the system call's entry and in an
  interrupt's handler too;
- in the program: every frame's name, module and line is the one that the source says, from memory
  alone (names of the library's exports only) and with the host's files; so at each instruction of
  a call and return;
- functions without unwind information: one with a frame pointer is a guess on x86_64, and so is
  all that follows; at one without the backtrace ends and says so;
- a host file of another build is refused, by its build id or its code;
- breakpoints by name, module!name and file:line, only in the process they were set in; names that are
  not there; the prompt's b, bt, list, info sym;
- DAP: stackTrace with sources, the scopes of outer frames, setBreakpoints;
- --gdb: gdb-multiarch's backtrace of the program at the same stop is the same.
Times are printed as PYDBG-TIMING.
"""
import argparse
import base64
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time

from dapclient import Client
from testlib import Checks
from testmachine import Agent, Machine

PANDA_TEST = dict(area="debugger", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64"], plugins=["hooks", "osi", "osi_isf"],
                  variants=dict(smp=[1, 4]), timeout=600)

from frames_programs import PROGRAMS  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
ap.add_argument("--isf")
ap.add_argument("--gdb", help="compare with this gdb (gdb-multiarch)")
opt = ap.parse_args()
m = Machine(opt.image, smp=opt.smp)
arch = m.arch
KSYM = {"x86_64": "__x64_sys_read", "aarch64": "__arm64_sys_read"}[arch]
kernel = m.image["extra_args"][m.image["extra_args"].index("-kernel") + 1]
isf = opt.isf or os.path.join(os.path.dirname(kernel),
                              f"cosi.{os.path.basename(kernel).rsplit('.', 1)[1]}.json.xz")
gdb_socket = os.path.join(tempfile.mkdtemp(prefix="frames-"), "gdb")
panda = m.panda(extra_args=["-gdb", f"unix:{gdb_socket},server=on,wait=off"] if opt.gdb else [])
agent = Agent(panda)
C = Checks(arch)
HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = open(os.path.join(HERE, "programs", "frames.c")).read().split("\n")
LINE = {k: next(i for i, s in enumerate(SOURCE, 1) if f"LINE: {k} " in s)
        for k in ("outer", "middle", "deepest", "callback", "main")}
CHAIN = ["deepest", "middle", "middle", "middle", "go", "callback", "frames_inner", "frames_outer", "run",
         "_start_c", "_start"]


def program(key):
    return base64.b64decode(PROGRAMS[key])


def stripped(elf):
    """The file as `strip` leaves it for the loader: no sections, nothing past the segments."""
    phoff, phnum = struct.unpack_from("<Q", elf, 32)[0], struct.unpack_from("<H", elf, 56)[0]
    end = 0
    for i in range(phnum):
        kind, _, offset, _, _, size = struct.unpack_from("<IIQQQQ", elf, phoff + 56 * i)
        end = max(end, offset + size if kind == 1 else 0)
    out = bytearray(elf[:end])
    struct.pack_into("<Q", out, 40, 0)
    struct.pack_into("<HHH", out, 58, 0, 0, 0)
    return bytes(out)


def names(frames):
    return [f.name for f in frames]


def guest(cmd):
    t = threading.Thread(target=agent.run, args=(cmd,), daemon=True)
    t.start()
    return t


def stop_at(dbg, where, cond=None, **kw):
    bp = dbg.breakpoint(where, cond=cond, **kw)
    if dbg.stop_info:
        dbg.cont()
    s = dbg.wait(30)
    bp.delete()
    return s


def in_program(cpu):
    return panda.dbg.proc(cpu) == "frames"


def gdb_frames(host):
    """gdb's frames of the program: [(name, line)]."""
    dbg = panda.dbg
    args = ["-ex", "set confirm off", "-ex", "set pagination off", "-ex", "set auto-load off",
            "-ex", f"set architecture {dict(x86_64='i386:x86-64', aarch64='aarch64')[arch]}",
            "-ex", f"target remote {gdb_socket}",
            "-ex", f"thread {dbg.stop_info.cpu.cpu_index + 1}"]    # gdb starts at the first vCPU
    for i in dbg.symbols.images():
        if i.name in host:
            args += ["-ex", f"add-symbol-file {host[i.name]} -o {i.bias:#x}"]
    run = subprocess.run([opt.gdb, "-nx", "-q", "-batch", *args, "-ex", "echo BACKTRACE\\n", "-ex", "bt",
                          "-ex", "disconnect"],
                         capture_output=True, text=True, timeout=120)
    out = []
    for text in run.stdout.partition("BACKTRACE\n")[2].split("\n"):
        f = re.match(r"#\d+\s+(?:0x[0-9a-f]+ in )?([\w?]+) \(.*?\)(?: at .*:(\d+))?$", text)
        if f:
            out.append((f[1], int(f[2]) if f[2] else None))
    return out, run.stdout + run.stderr


def session():
    dbg = panda.dbg
    host = tempfile.mkdtemp(prefix="frames-")
    files = {"frames": os.path.join(host, "frames"), "libframes.so": os.path.join(host, "libframes.so")}
    for (name, path), key in zip(files.items(), (arch, arch + "-lib")):
        with open(path, "wb") as f:
            f.write(program(key))
    agent.put("/tmp/frames", stripped(program(arch)))
    agent.put("/tmp/libframes.so", stripped(program(arch + "-lib")))
    agent.run("/tmp/frames >/dev/null 2>&1 &")
    time.sleep(0.3)

    # nothing loaded; the first question
    dbg.interrupt()
    dbg.wait(10)
    dbg.context_text()
    C.check("nothing is loaded before the first question", dbg._symbols is None and
            "osi_isf" not in panda.plugins and "pandare2.dbgsyms" not in sys.modules)
    dbg.symbols.isf = isf
    t0 = time.perf_counter()
    k = dbg.symbols.kernel()
    print(f"PYDBG-TIMING kernel_symbols_ms={(time.perf_counter() - t0) * 1e3:.1f}", flush=True)
    C.check("the kernel's symbols are its kallsyms", not isinstance(k, str) and k.why is None and
            len(k.symbols) > 50000, k if isinstance(k, str) else (k.why, len(k.symbols)))

    # in the kernel, called by the program
    s = stop_at(dbg, KSYM, in_program)
    C.check("a breakpoint by the name of a kernel function", s is not None and
            dbg.symbols.name(s.pc) == KSYM, s)
    t0 = time.perf_counter()
    b = dbg.bt()
    t1 = time.perf_counter()
    b2 = dbg.bt()
    t2 = time.perf_counter()
    print(f"PYDBG-TIMING first_bt_ms={(t1 - t0) * 1e3:.2f} again_ms={(t2 - t1) * 1e3:.2f} "
          f"frames={len(b)}", flush=True)
    print(b)
    at = next((i for i, f in enumerate(b) if not f.kernel), None)
    C.check("the backtrace goes from the kernel into the program", at and b[at].how == "trap" and
            all(f.kernel for f in b[:at]) and not any(f.kernel for f in b[at:]), b)
    C.check("the kernel's frames all have names", at and all(f.name for f in b[:at]), b)
    user = b[at:] if at else []
    C.check("the program's frames, from memory alone", len(user) == len(CHAIN) - 1 or
            len(user) == len(CHAIN), b)
    C.check("without a file, only the library's export has a name", all(
        f.name in (None, "frames_outer") for f in user) and "frames_outer" in names(user), names(user))
    C.check("a second backtrace is the same", str(b) == str(b2))
    C.check("no frame is a guess", all(f.sure for f in b), b)

    # another build of it on the host
    wrong = os.path.join(host, "wrong")
    os.mkdir(wrong)
    data = bytearray(program(arch))
    at_id = data.index(b"GNU\0") + 4
    data[at_id] ^= 1
    with open(os.path.join(wrong, "frames"), "wb") as f:
        f.write(data)
    dbg.symbols.add(os.path.join(wrong, "frames"))
    image = next(i for i in dbg.symbols.images() if i.name == "frames")
    C.check("a file of another build is refused", image.file is None and
            "another build" in (image.why or ""), image)
    dbg.symbols._files.clear()

    # the whole files
    for path in files.values():
        dbg.symbols.add(path)
    dbg.symbols.map_source("/src/frames", os.path.join(HERE, "programs"))
    t0 = time.perf_counter()
    b = dbg.bt()
    print(f"PYDBG-TIMING first_bt_with_files_ms={(time.perf_counter() - t0) * 1e3:.2f}", flush=True)
    print(b)
    user = [f for f in b if not f.kernel]
    C.check("names with the host's files", names(user) == CHAIN, names(user))
    C.check("it goes to the outermost frame", b.complete, b.end)
    want = {"callback": "callback", "frames_outer": "outer", "run": "main"}
    got = {f.name: f.line for f in user}
    # the system call is in an inline function of sys.h
    C.check("lines are the source's", user and user[0].file == "/src/frames/sys.h" and
            all(got.get(n) == LINE[t] for n, t in want.items()) and
            [f.line for f in user if f.name == "middle"] ==
            [LINE["deepest"], LINE["middle"], LINE["middle"]], got)
    C.check("modules", [f.module for f in user] == ["frames"] * 6 + ["libframes.so"] * 2 +
            ["frames"] * 3, [f.module for f in user])
    prologue(dbg)
    program_stops(dbg, files)
    kernel_stops(dbg)
    no_cfi(dbg)
    by_name(dbg)
    dap(dbg)
    dbg.cont()


def prologue(dbg):
    """At every instruction from the call of deepest() to its return, the callers are the same."""
    s = stop_at(dbg, "frames!deepest")
    C.check("a breakpoint by a program function's name", s is not None and in_program(s.cpu), s)
    bad, n, seen = [], 0, set()
    cpu = s.cpu
    for _ in range(400):
        if not panda.in_kernel(cpu):
            b, n = dbg.bt(cpu), n + 1
            seen.add(b[0].name)
            chain = CHAIN if b[0].name == "deepest" else CHAIN[1:]
            if names(b) != chain or not b.complete or not all(f.sure for f in b):
                bad.append(str(b))
            if b[0].name == "middle":
                break
            s = dbg.next(cpu, timeout=30)
            cpu = s.cpu
        else:
            break
    C.check("the callers at each instruction of a function", not bad and n > 5 and
            seen == {"deepest", "middle"}, (n, seen, bad[:2]))


def program_stops(dbg, files):
    s = stop_at(dbg, "libframes.so!frames_outer")
    b = dbg.bt()
    C.check("in the library", s is not None and names(b) == ["frames_outer", *CHAIN[8:]], names(b))
    s = stop_at(dbg, f"frames.c:{LINE['deepest']}")
    b = dbg.bt()
    C.check("a breakpoint on a line", b[0].name == "middle" and b[0].line == LINE["deepest"], b)
    text = dbg.cmd("list")
    C.check("list shows the source", f"=> {LINE['deepest']}" in text and "LINE: deepest" in text, text)
    if opt.gdb:
        theirs, raw = gdb_frames(files)
        ours = [(f.name, f.line) for f in b]
        print(raw)
        while theirs and theirs[-1][0] == "??":     # x86_64: past _start gdb takes the arguments for callers
            theirs.pop()
        C.check("gdb's backtrace is the same", theirs == ours, (theirs, ours))
        C.check("and it is still at the stop", dbg.stop_info is not None)


def kernel_stops(dbg):
    # the kernel's own unwinder, on the same stack: /proc/self/stack
    agent_out = {}
    if dbg.stop_info:
        dbg.cont()

    def cat():
        agent_out["r"] = agent.run("cat /proc/self/stack > /tmp/stack 2>&1")
    who = {"x86_64": "proc_pid_stack", "aarch64": "proc_pid_stack"}[arch]
    bp = dbg.breakpoint(who)
    t = threading.Thread(target=cat, daemon=True)
    t.start()
    s = dbg.wait(30)
    bp.delete()
    if s is None:
        C.check("/proc/self/stack", False, "never read")
    else:
        b = dbg.bt()
        dbg.cont()
        t.join(30)
        text = agent.get("/tmp/stack").decode()
        theirs = [line.split()[1].split("+")[0] for line in text.split("\n") if line.startswith("[<")]
        ours = names([f for f in b if f.kernel])
        # it stops at the entry of the function whose callers it prints, itself first
        theirs = [n for n in theirs if n != "stack_trace_save_tsk"]
        C.check("the kernel's frames are those of its own unwinder", len(theirs) > 5 and
                theirs == ours, (theirs, ours))

    # the system call's first instruction in the kernel, and an interrupt
    entry = {"x86_64": "entry_SYSCALL_64", "aarch64": "vectors+0x400"}[arch]
    s = stop_at(dbg, entry, in_program)
    b = dbg.bt()
    C.check("at the system call's entry", names(b)[0] == entry.split("+")[0] and b[1].how == "trap" and
            names(b)[-4:] == ["frames_outer", *CHAIN[8:]][-4:] and b.complete, b)
    s = stop_at(dbg, {"x86_64": "sysvec_apic_timer_interrupt", "aarch64": "generic_handle_domain_irq"}[arch])
    if s is not None:
        b = dbg.bt()
        print(b)
        # AArch64: start_kernel's code, which would show that its caller is certain, is freed after boot
        C.check("in an interrupt: to the outermost frame", b.end == "the outermost frame" and
                all(f.sure for f in b[:-1]) and any(f.how == "trap" for f in b) and
                (b.complete or arch == "aarch64"), (b, b.end))


def no_cfi(dbg):
    """Functions that the program has no unwind information for."""
    dbg.cont()
    agent.run("cp /tmp/frames /tmp/plain; cp /tmp/frames /tmp/bare; (/tmp/plain plain & /tmp/bare bare &) "
              ">/dev/null 2>&1; sleep 0.3")
    for name in ("plain", "bare"):
        s = stop_at(dbg, KSYM, lambda cpu: panda.dbg.proc(cpu) == name)
        if s is None:
            C.check(f"{name} ran", False)
            continue
        b = dbg.bt()
        print(b)
        user = [f for f in b if not f.kernel]
        i = names(user).index(name) if name in names(user) else None
        if name == "plain":
            C.check("a function with only a frame pointer: found", names(user) ==
                    [*CHAIN[:5], "plain", *CHAIN[5:]], b)
            if arch == "x86_64":
                C.check("and what is past it is marked as a guess", [f.sure for f in user] ==
                        [True] * 6 + [False] * 6 and "guess" in str(b) and not b.complete, b)
            else:
                C.check("and its code shows that it is certain", user[6].how == "code" and b.complete, b)
        else:
            C.check("a function that keeps no frame pointer: the end, and why", i is not None and
                    i == len(user) - 1 and not b.complete and "no unwind information" in b.end, (b, b.end))
    dbg.cont()
    agent.run("killall plain bare")


def ended(dbg):
    """Later processes with the page table's address of one that has ended, and the program where it was."""
    agent.run("echo 0 > /proc/sys/kernel/randomize_va_space; killall frames; (/tmp/frames &) >/dev/null 2>&1; sleep 0.3")
    s = stop_at(dbg, KSYM, in_program)
    was, asid = panda.get_current_process(s.cpu).pid, panda.current_asid(s.cpu)
    stopping, there = set(), set()
    bp = dbg.breakpoint("frames!go", cond=lambda cpu: stopping.add(panda.get_current_process(cpu).pid))
    hook = panda.hook(bp.addr, kernel=False, asid=asid)(
        lambda cpu, tb, h: there.add(panda.get_current_process(cpu).pid))
    dbg.cont()
    agent.run(f"sleep 0.1; kill {was}; "
              "for i in 1 2 3 4 5 6 7 8; do /tmp/frames >/dev/null 2>&1 & sleep 0.05; kill $!; done")
    hook.delete()
    bp.delete()
    print(f"PYDBG ended: {was}, in its address space later: {there - {was}}")
    C.check("not in a later process where the ended one was", stopping == {was}, (was, stopping, there))
    agent.run("echo 2 > /proc/sys/kernel/randomize_va_space; (/tmp/frames &) >/dev/null 2>&1; sleep 0.3")   # past load()


def by_name(dbg):
    from pandare2.dbgsyms import NoSymbols
    # the same program again, at other addresses: the breakpoint is not for it
    s = stop_at(dbg, KSYM, in_program)
    agent_asid = panda.current_asid(s.cpu)
    bp = dbg.breakpoint("frames!go")
    dbg.cont()
    asids = set()
    for _ in range(3):
        s = dbg.wait(30)
        asids.add(panda.current_asid(s.cpu))
        C.check("the breakpoint by name hits", s.reason is bp and dbg.symbols.name(s.pc) == "go", s)
        dbg.cont()
    bp.delete()
    C.check("only in its process", asids == {agent_asid}, asids)
    ended(dbg)
    s = stop_at(dbg, KSYM, in_program)
    for bad in ("no_such_function", "frames!vfs_read", "nowhere.so!go", "frames.c:99999"):
        try:
            got = dbg.breakpoint(bad)
            C.check(f"refused: {bad}", False, got)
        except NoSymbols as e:
            C.check(f"refused: {bad}", "no " in str(e), e)
    try:
        got = dbg.breakpoint("memcpy")
        C.check("a name that kernel and program both have", False, got)
    except ValueError as e:
        C.check("a name that kernel and program both have", "kernel!memcpy" in str(e) and "frames!memcpy" in str(e), e)
    C.check("the kernel's functions by module", dbg.symbols.find("kernel!vfs_read")[0].kernel)
    said = dbg.cmd("b go")
    C.check("the prompt's b takes a name", said and said.endswith("(frames!go)") and "go" in dbg.cmd("info b"), said)
    dbg.cmd("delete")
    C.check("and an expression", dbg.cmd("b $pc + 4").endswith(f"{dbg.pc() + 4:#x}"))
    dbg.cmd("delete")
    C.check("bt at the prompt", KSYM in dbg.cmd("bt") and "ends here: the limit of 2" in dbg.cmd("bt 2"))
    C.check("info sym", dbg.cmd(f"info sym {dbg.pc() + 1:#x}").endswith(f"{KSYM}+0x1"),
            dbg.cmd(f"info sym {dbg.pc() + 1:#x}"))
    C.check("the context view has names now", f"<{KSYM}>" in dbg.context_text(), dbg.context_text())


def dap(dbg):
    server = dbg.serve_dap(port=0)
    c = Client(server.address)
    c.attach()
    c.event("stopped")                  # the stop that it is at
    top = dbg.stop_info.cpu.cpu_index + 1
    trace = c.ok("stackTrace", threadId=top)
    frames, b = trace["stackFrames"], dbg.bt()
    C.check("DAP: the frames", [re.split(r"[+ ]", f["name"])[0] for f in frames] == names(b) and
            trace["totalFrames"] == len(b), frames)
    part = c.ok("stackTrace", threadId=top, startFrame=2, levels=3)
    C.check("DAP: some of them", part["stackFrames"] == frames[2:5], part)
    mine = next(f for f in frames if f["name"].startswith("deepest"))
    outer = next(f for f in frames if f["name"].startswith("callback"))
    C.check("DAP: the source", outer.get("line") == LINE["callback"] and
            os.path.samefile(outer["source"]["path"], os.path.join(HERE, "programs", "frames.c")), outer)
    scopes = c.ok("scopes", frameId=mine["id"])["scopes"]
    regs = c.ok("variables", variablesReference=scopes[0]["variablesReference"])["variables"]
    f = next(f for f in b if f.name == "deepest")
    C.check("DAP: an outer frame's registers are its own", len(scopes) == 1 and
            {r["name"]: int(r["value"], 16) for r in regs} == {**f.regs, "pc": f.pc}, regs)
    got = c.ok("setBreakpoints", source=dict(path=outer["source"]["path"]),
               breakpoints=[dict(line=LINE["callback"]), dict(line=99999)])["breakpoints"]
    C.check("DAP: a breakpoint on a line", got[0]["verified"] and got[0]["line"] == LINE["callback"] and
            not got[1]["verified"], got)
    c.ok("continue", threadId=top)
    e = c.event("stopped")
    C.check("DAP: it stops there", e.get("hitBreakpointIds") == [got[0]["id"]] and
            dbg.bt()[0].name == "callback", (e, got, str(dbg.bt())[:300]))
    c.ok("disconnect")
    c.close()
    server.close()
    if dbg.stop_info is None:
        dbg.interrupt()
        dbg.wait(10)


@panda.queue_blocking
def drive():
    try:
        m.revert(panda, agent)
        session()
    except BaseException:
        import traceback
        C.check("no exception", False, traceback.format_exc())
    finally:
        panda.end_analysis()


panda.run()
sys.exit(C.report(f"pydbg_symbols {arch} smp {opt.smp}"))
