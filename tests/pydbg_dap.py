"""dbg.serve_dap(): the Debug Adapter Protocol, over a socket, with a client of the test's own.

Run: panda-python tests/pydbg_dap.py <dir>/busybox-<arch>.json [--smp N]
(an image from tests/mkbusybox.py; the machine is tests/testmachine.py's, the client
tests/dapclient.py. Under KVM: tests/pydbg_kvm.py)

- framing: an HTTP request, any other header, a body or a header that is too long, a body that is
  not JSON or not a request, and a client that says nothing: the connection ends without an answer,
  and the server goes on. A mistake inside a request gets an error response;
- addresses: loopback only, unless allow_remote; a Unix socket has mode 0600;
- attach to a running and to a stopped VM, one client at a time, and again after each way to leave;
- stops: the client's breakpoints with conditions and hit conditions, pause, dbg.stop() from a
  callback, a script's breakpoint, step() and cont(), and what the console does;
- what a stop shows: threads, the frame, registers, the stack, memory, disassembly (as many rows as
  asked for, around, before and past what can be read), setVariable, writeMemory, evaluate, hover;
- stepIn, next and stepOut, and pause during one; a step onto a breakpoint is its hit; next follows
  its thread to another vCPU;
- leaving: disconnect, a dropped connection in the middle of a step, suspendDebuggee; the
  client's breakpoints are gone, the script's stay, and the VM runs, unless it was stopped at first or
  is at a stop that the client did not make: a script's breakpoint, stop(), step() or interrupt(), gdb's;
- a client that stops reading: it is disconnected, and the guest was never held up;
- `terminated` when the machine ends.
Round trips are printed as PYDBG-TIMING.
"""
import argparse
import base64
import json
import os
import socket
import stat
import sys
import threading
import time

from dapclient import Client
from testlib import Checks
from testmachine import Agent, Machine

PANDA_TEST = dict(area="debugger", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64"], plugins=["hooks"],
                  variants=dict(smp=[1, 4]), timeout=600)

from stepover_programs import PROGRAMS  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
opt = ap.parse_args()
m = Machine(opt.image, smp=opt.smp)
arch = m.arch
KSYM = {"x86_64": "__x64_sys_read", "aarch64": "__arm64_sys_read"}[arch]
SP, PC, WHO, REG = {"x86_64": ("RSP", "RIP", "R15", "RAX"), "aarch64": ("SP", "PC", "X28", "X0")}[arch]
panda = m.panda()
agent = Agent(panda)
C = Checks(arch)
timing = {}
last = {}           # the client that is attached when the machine ends


def elf():
    return base64.b64decode(PROGRAMS[arch])


NAMES = ("work work_end fact fact_ret tail tail_ret thunked thunked_ret spin spin_ret flag leaf "
         "mwork hop hop_in hop_ret vf_ret mwork_end").split()
at = elf().index(b"STEPOVER") + 8
L = {n: int.from_bytes(elf()[at + 8 * i:at + 8 * i + 8], "little") for i, n in enumerate(NAMES)}


def guest(cmd="cat /proc/version"):
    t = threading.Thread(target=agent.run, args=(cmd,), daemon=True)
    t.start()
    return t


def alive(seconds=20):
    """The guest runs, and answers."""
    t = guest("true")
    t.join(seconds)
    return not t.is_alive()


def until(cond, seconds=10):
    end = time.monotonic() + seconds
    while not cond() and time.monotonic() < end:
        time.sleep(0.01)
    return bool(cond())


def median_ms(fn, n=50):
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        ts.append(time.perf_counter() - t0)
    return round(sorted(ts)[n // 2] * 1e3, 3)


def framing(dbg, server):
    from pandare2 import dap
    good = json.dumps(dict(seq=1, type="request", command="initialize")).encode()

    def framed(body):
        return b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
    bad = {
        "a web page's POST": b"POST / HTTP/1.1\r\nHost: 127.0.0.1:4711\r\nContent-Length: %d\r\n\r\n%s"
                             % (len(framed(good)), framed(good)),
        "a GET": b"GET / HTTP/1.1\r\n\r\n",
        "one wrong byte": b"P",
        "another header first": b"Content-Type: x\r\n" + framed(good),
        "a second header": b"Content-Length: %d\r\nX: y\r\n\r\n%s" % (len(good), good),
        "a header in lower case": framed(good).lower(),
        "no number": b"Content-Length: x\r\n\r\n",
        "a negative length": b"Content-Length: -5\r\n\r\n",
        "a line end of its own": b"Content-Length: %d\n\n%s" % (len(good), good),
        "a long header": b"Content-Length: " + b"1" * 5000,
        "a big body": b"Content-Length: 99999999\r\n\r\n",
        "not JSON": framed(b"initialize"),
        "not UTF-8": framed(b'{"seq":1,"type":"request","command":"\xff\xfe"}'),
        "deep JSON": framed(b"[" * 200000),
        "a list": framed(b"[1]"),
        "a response": framed(b'{"seq":1,"type":"response","command":"initialize"}'),
        "no seq": framed(b'{"type":"request","command":"initialize"}'),
    }
    wrong = []
    for name, data in bad.items():
        with socket.create_connection(server.address) as s:
            s.settimeout(5)
            got = b""
            try:
                s.sendall(data)
                while piece := s.recv(4096):
                    got += piece
            except ConnectionError:
                pass
            except TimeoutError:
                got = "still open"
            if got != b"":
                wrong.append((name, got))
    C.check("what is not DAP ends the connection, unanswered", not wrong, wrong)
    s = socket.create_connection(server.address)
    data = framed(good)
    for i in range(len(data)):
        s.sendall(data[i:i + 1])
        time.sleep(0.0005)
    s.settimeout(5)
    C.check("a request in pieces", b'"success": true' in s.recv(4096), None)
    s.close()
    hello, dap.HELLO_TIMEOUT = dap.HELLO_TIMEOUT, 0.5
    many = [socket.create_connection(server.address) for _ in range(20)]
    time.sleep(1)
    dap.HELLO_TIMEOUT = hello
    ends = 0
    for s in many:
        s.settimeout(5)
        try:
            ends += s.recv(1) == b""
        except ConnectionError:
            ends += 1
        s.close()
    C.check("connections that say nothing end", ends == 20, ends)

    c = Client(server.address)
    r = c.request("threads")
    C.check("nothing before initialize", r["success"] is False and "initialize" in r["message"], r)
    caps = c.ok("initialize", adapterID="x")
    C.check("capabilities", caps.get("supportsInstructionBreakpoints") and
            caps.get("supportsDisassembleRequest") and "supportsStepBack" not in caps, caps)
    r = [c.request("threads"), c.request("stepBack"), c.request("initialize"), c.request("nonsense")]
    C.check("errors: not attached, not supported, twice", not any(x["success"] for x in r) and
            all(x["message"] for x in r), r)
    c.ok("attach")
    c.ok("configurationDone")
    wrong = []
    for cmd, args in (("variables", {}), ("variables", {"variablesReference": 1}), ("stackTrace", {}),
                      ("readMemory", {"memoryReference": "0x10", "count": 1}), ("next", {"threadId": 1}),
                      ("continue", {"threadId": 1}), ("evaluate", {}), ("setInstructionBreakpoints", {}),
                      ("evaluate", {"expression": "$pc", "context": "watch"}),
                      ("evaluate", {"expression": "rax", "context": "hover"}), ("attach", {})):
        r = c.request(cmd, **args)
        if r is None or r["success"] or not r["message"]:
            wrong.append((cmd, args, r))
    c.sock.sendall(framed(b'{"seq":900,"type":"request","command":"stackTrace","arguments":[1]}'))
    r = c.response(900)
    C.check("a mistake is an error response, also while the VM runs", not wrong and r and
            r["success"] is False, (wrong, r))
    r = c.ok("setBreakpoints", source={"path": "/x.c"}, breakpoints=[{"line": 1}, {"line": 2}])
    C.check("source breakpoints are not verified", [b["verified"] for b in r["breakpoints"]] ==
            [False] * 2, r)
    c.ok("disconnect")
    C.check("the server hangs up after disconnect", c.wait_closed(), None)
    C.check("the guest runs", alive() and dbg.stop_info is None, dbg.stop_info)


def addresses(dbg):
    for host in ("0.0.0.0", "::", ""):
        try:
            s = dbg.serve_dap(port=0, host=host)
            s.close()
            C.check(f"{host!r} is refused", False, s)
        except ValueError as e:
            C.check(f"{host!r} is refused", "loopback" in str(e), str(e))
    s = dbg.serve_dap(port=0, host="0.0.0.0", allow_remote=True)
    c = Client(("127.0.0.1", s.address[1]))
    C.check("allow_remote", c.request("initialize")["success"], s)
    s.close()
    C.check("close() ends its connections", c.wait_closed(), None)
    path = os.path.join(m.tmp, "dap.sock")
    old = os.umask(0)
    s = dbg.serve_dap(path=path)
    os.umask(old)
    st = os.stat(path)
    c = Client(path)
    ok = c.attach() and c.ok("disconnect") == {}
    C.check("a Unix socket, mode 0600", ok and stat.S_ISSOCK(st.st_mode) and
            stat.S_IMODE(st.st_mode) == 0o600, oct(st.st_mode))
    try:
        dbg.serve_dap(path=path)
        C.check("a path in use is refused", False)
    except OSError as e:
        C.check("a path in use is refused", os.path.exists(path), str(e))
    s.close()
    gone = not os.path.exists(path)
    left = socket.socket(socket.AF_UNIX)
    left.bind(path)
    left.close()
    s = dbg.serve_dap(path=path)
    C.check("close() removes the socket, and one left behind is replaced", gone and
            Client(path).request("initialize")["success"], gone)
    s.close()
    with open(path, "w"):
        pass
    try:
        dbg.serve_dap(path=path)
        C.check("a file is not replaced", False)
    except OSError:
        C.check("a file is not replaced", os.path.isfile(path))


def leave(c):
    c.ok("disconnect")
    c.wait_closed()


def inspect(dbg, server, ksym):
    c = Client(server.address)
    c.attach()
    r = c.ok("setInstructionBreakpoints", breakpoints=[
        {"instructionReference": f"{ksym - 4:#x}", "offset": 4},
        {"instructionReference": f"{ksym:#x}", "condition": "1 +"},
        {"instructionReference": f"{ksym:#x}", "condition": "$nonsense == 1"},
        {"instructionReference": f"{ksym:#x}", "hitCondition": "often"},
        {"instructionReference": "main"}])["breakpoints"]
    C.check("a breakpoint is verified, and wrong ones say why", [b["verified"] for b in r] ==
            [True] + [False] * 4 and all(b.get("message") for b in r[1:]), r)
    t = guest()
    e = c.event("stopped")
    s = dbg.stop_info
    C.check("stopped at the breakpoint", e and e["reason"] == "instruction breakpoint" and
            e["hitBreakpointIds"] == [r[0]["id"]] and e["allThreadsStopped"] and
            e["threadId"] == s.cpu.cpu_index + 1 and s.pc == ksym, (e, s))
    th = e["threadId"]
    c.ok("setInstructionBreakpoints", breakpoints=[])
    C.check("the breakpoints are replaced", dbg.breakpoints == [], dbg.breakpoints)
    threads = c.ok("threads")["threads"]
    C.check("threads are the vCPUs", [x["id"] for x in threads] == list(range(1, opt.smp + 1)), threads)
    st = c.ok("stackTrace", threadId=th, startFrame=0, levels=20)
    f = st["stackFrames"][0]
    C.check("one frame, the pc", st["totalFrames"] == 1 and len(st["stackFrames"]) == 1 and
            f["instructionPointerReference"] == f"{ksym:#x}" and f["line"] == 0, st)
    scopes = c.ok("scopes", frameId=f["id"])["scopes"]
    names = [x["name"] for x in scopes]
    C.check("scopes", names[:2] == ["Registers: general", "Registers: special"] and
            names[-1] == "Stack", names)
    got = {}
    for x in scopes[:-1]:
        for v in c.ok("variables", variablesReference=x["variablesReference"])["variables"]:
            got[v["name"]] = v["value"]
    want = {x.name: x.value for g in dbg.reg_groups().values() for x in g}
    C.check("the registers", {k: int(v, 16) for k, v in got.items()} == want and
            len(got[REG]) == 18, got)
    v = c.ok("variables", variablesReference=scopes[-1]["variablesReference"])["variables"]
    sp = dbg.reg(SP)
    data = dbg.read_some(sp, 256)           # the stack may end before that
    C.check("the stack", len(v) == 32 and len(data) >= 64 and
            [x["value"] for x in v] == [f"{int.from_bytes(data[i:i + 8], 'little'):#018x}"
                                        if i < len(data) else "unreadable" for i in range(0, 256, 8)] and
            [int(x["memoryReference"], 16) for x in v] == list(range(sp, sp + 256, 8)), v)
    ref = scopes[0]["variablesReference"]
    C.check("some of the variables", [x["name"] for x in c.ok("variables", variablesReference=ref, start=1,
            count=2)["variables"]] == [r.name for r in dbg.reg_groups()["general"][1:3]], None)

    # setting
    old = dbg.reg(REG)
    r = c.ok("setVariable", variablesReference=ref, name=REG, value="0x1234")
    C.check("setVariable", int(r["value"], 16) == 0x1234 == dbg.reg(REG), r)
    bad = [c.request("setVariable", variablesReference=ref, name=REG, value=v) for v in
           ("zero", "0x1" + "0" * 16, "-1")] + [c.request("setVariable", variablesReference=ref + 1,
                                               name=dbg.reg_groups()["special"][1].name, value="0")]
    C.check("setVariable refuses", not any(x["success"] for x in bad) and dbg.reg(REG) == 0x1234, bad)
    c.ok("setVariable", variablesReference=ref, name=REG, value=str(old))
    c.ok("setVariable", variablesReference=ref + 1, name=PC, value=f"{ksym + 64:#x}")
    e = c.event("invalidated", timeout=5)
    C.check("setting the pc", dbg.pc() == ksym + 64 and e is not None, (hex(dbg.pc()), e))
    c.ok("setVariable", variablesReference=ref + 1, name=PC, value=f"{ksym:#x}")

    # memory
    r = c.ok("readMemory", memoryReference=f"{ksym:#x}", offset=-8, count=64)
    C.check("readMemory", base64.b64decode(r["data"]) == dbg.read(ksym - 8, 64) and
            int(r["address"], 16) == ksym - 8, r)
    r = c.ok("readMemory", memoryReference="0x10", count=16)
    C.check("memory that can't be read", r["unreadableBytes"] == 16 and r["data"] == "", r)
    low = sp - 4096
    was = dbg.read(low, 8)
    r = c.ok("writeMemory", memoryReference=f"{low:#x}", data=base64.b64encode(b"debugger").decode())
    C.check("writeMemory", r["bytesWritten"] == 8 and dbg.read(low, 8) == b"debugger", r)
    dbg.write(low, was)
    r = [c.request("writeMemory", memoryReference="0x10", data="AAAA"),
         c.request("writeMemory", memoryReference=f"{low:#x}", data="?"),
         c.request("readMemory", memoryReference=f"{low:#x}", count=1 << 30),
         c.request("readMemory", memoryReference=f"{low:#x}", count=-1)]
    C.check("memory requests that fail", not any(x["success"] for x in r), r)

    # disassembly
    def rows(ref, first, count, offset=0):
        return c.ok("disassemble", memoryReference=ref, instructionOffset=first, instructionCount=count,
                    offset=offset, resolveSymbols=True)["instructions"]
    here = f"{ksym:#x}"
    ahead = rows(here, 0, 20)
    C.check("disassemble", [int(i["address"], 16) for i in ahead] == [i.addr for i in dbg.insns(n=20)] and
            [i["instruction"] for i in ahead] == [i.text for i in dbg.insns(n=20)] and
            bytes.fromhex(ahead[0]["instructionBytes"]) == dbg.insns(n=1)[0].raw, ahead)
    odd = []
    for ref, first, count, offset in [(here, a, n, o) for a in (-200, -50, -1, 0, 7) for n in
                                      (0, 1, 50, 400) for o in (0, 16)] + \
            [("0x10", -5, 10, 0), ("0x0", -50, 100, 0), ("0xfffffffffffffff0", 0, 50, 0)]:
        got = rows(ref, first, count, offset)
        a = [int(i["address"], 16) for i in got]
        start = int(ref, 16) + offset
        if len(got) != count or a != sorted(a) or \
                (first <= 0 < first + count and a[-first] != start):
            odd.append((ref, first, count, len(got), got[:3]))
    C.check("always as many rows as asked for, in order, the reference in its place", not odd, odd)
    C.check("the rows before join the ones after", rows(here, -30, 40)[30:] == ahead[:10], None)

    # evaluate
    def ev(text, context="repl", **more):
        return c.request("evaluate", expression=text, context=context, **more)
    C.check("evaluate: Python", ev("1 + 1")["body"]["result"] == "2" and
            ev("x = 5\nfor i in range(3):\n    print(i + x)")["body"]["result"] == "5\n6\n7" and
            ev("x")["body"]["result"] == "5", ev("x"))
    r = ev("p $pc")
    C.check("evaluate: shorthand", r["body"]["result"].startswith(f"{ksym:#x} "), r)
    r = ev("1 / 0")
    C.check("evaluate: an exception", not r["success"] and "ZeroDivisionError" in r["message"], r)
    C.check("evaluate: exit() is an error, not an exit", not ev("exit()")["success"] and
            ev("2")["success"], None)
    r = ev("$" + SP.lower() + " + 8", "watch")
    C.check("evaluate: watch", r["body"]["result"] == f"{sp + 8:#x}", r)
    r = ev(REG, "hover")
    C.check("evaluate: hover is a register, or nothing", int(r["body"]["result"], 16) == old and
            not ev("x", "hover")["success"], r)
    if opt.smp > 1:
        other = next(i for i in range(opt.smp) if i + 1 != th)
        cpu = dbg.cpus()[other]
        f = c.ok("stackTrace", threadId=other + 1)["stackFrames"][0]
        r = [ev("p $pc", frameId=f["id"])["body"]["result"].split()[0],
             ev("$pc", "watch", frameId=f["id"])["body"]["result"]]
        d = rows(f["instructionPointerReference"], 0, 1)
        C.check("another vCPU's frame", r == [f"{dbg.pc(cpu):#x}"] * 2 and
                f["instructionPointerReference"] == f"{dbg.pc(cpu):#x}@{other}" and
                int(d[0]["address"], 16) == dbg.pc(cpu), (r, f, d))

    # how long it takes
    def view():
        f = c.ok("stackTrace", threadId=th)["stackFrames"][0]
        for x in c.ok("scopes", frameId=f["id"])["scopes"][:1]:
            c.ok("variables", variablesReference=x["variablesReference"])
        rows(f["instructionPointerReference"], -50, 100)

    def step():
        c.ok("stepIn", threadId=th, granularity="instruction")
        assert c.event("stopped")["reason"] == "step"

    def step_and_view():
        c.send("stepIn", threadId=th)
        c.event("stopped")
        view()
    timing["registers_and_disassembly_ms"] = median_ms(view)
    timing["disassemble_200_before_ms"] = median_ms(lambda: rows(here, -200, 200), 20)
    timing["threads_ms"] = median_ms(lambda: c.ok("threads"))
    timing["step_in_ms"] = median_ms(step)
    timing["step_in_and_view_ms"] = median_ms(step_and_view)
    e = c.events()
    C.check("a client's own step is no continued event", "continued" not in e, set(e))
    c.ok("continue", threadId=th)
    t.join(30)
    C.check("continue", not t.is_alive() and dbg.stop_info is None, dbg.stop_info)
    leave(c)


def conditions(dbg, server, ksym):
    c = Client(server.address)
    c.attach()
    entries = []
    counting = panda.hook(ksym, kernel=True)(lambda cpu, tb, h: entries.append(1))

    def hits(**how):
        """The read()s, counted from 1, that a breakpoint stops at in a dd of 12."""
        entries.clear()
        c.ok("setInstructionBreakpoints", breakpoints=[{"instructionReference": f"{ksym:#x}", **how}])
        t = guest("dd if=/proc/version of=/dev/null bs=1 count=12 2>/dev/null")
        got = []
        while t.is_alive():
            e = c.event("stopped", timeout=0.3)
            if e is not None:
                got.append(len(entries))
                c.ok("continue", threadId=e["threadId"])
        return got
    every = hits()
    n = len(every)
    C.check("a breakpoint that is always hit", every == list(range(1, n + 1)) and n >= 12, every)
    C.check("hit conditions", [hits(hitCondition=h) for h in ("3", ">= 4", "% 5", "<3", "== 2")] ==
            [[3], list(range(4, n + 1)), [i for i in range(1, n + 1) if i % 5 == 0], [1, 2], [2]], n)
    third = {"x86_64": "RDI", "aarch64": "X0"}[arch]        # struct pt_regs *: never 0
    C.check("conditions", hits(condition=f"${third} == 0") == [] and
            hits(condition=f"${third.lower()} != 0 and cpu is not None", hitCondition="2") == [2], None)
    got = hits(condition="undefined_name", hitCondition="1")
    e = c.event("output", timeout=1)
    out = [x["body"] for x in c.log if x.get("event") == "output"]
    C.check("a condition that raises stops, and says why", got == every and
            any("NameError" in o["output"] for o in out), (got, out[:2], e))
    a = {"instructionReference": f"{ksym:#x}", "condition": "False"}
    one = c.ok("setInstructionBreakpoints", breakpoints=[a])["breakpoints"][0]["id"]
    two = [b["id"] for b in c.ok("setInstructionBreakpoints", breakpoints=[
        a, {"instructionReference": f"{ksym + 4:#x}", "condition": "False"}])["breakpoints"]]
    C.check("a breakpoint that stays keeps its id", two[0] == one != two[1], (one, two))
    counting.delete()
    leave(c)
    C.check("the breakpoints left with the client", dbg.breakpoints == [], dbg.breakpoints)


def script_stops(dbg, server, ksym):
    c = Client(server.address)
    c.attach()

    @panda.hook(ksym, kernel=True)
    def stopper(cpu, tb, h):
        stopper.disable()
        dbg.stop(cpu, "from a hook")
    t = guest()
    e = c.event("stopped", "continued")
    C.check("a stop from a callback", e and e["event"] == "stopped" and e["reason"] == "pause" and
            "from a hook" in e["description"], e)
    dbg.step(3)
    got = [c.event("stopped", "continued") for _ in range(2)]
    C.check("a script's step", [g and g["event"] for g in got] == ["continued", "stopped"] and
            got[0]["allThreadsContinued"] is False and got[1]["reason"] == "step", got)
    dbg.cont()
    e = c.event("stopped", "continued")
    C.check("a script's cont()", e and e["event"] == "continued" and e["allThreadsContinued"], e)
    t.join(30)
    bp = dbg.breakpoint(ksym, kernel=True)
    t = guest()
    e = c.event("stopped", "continued")
    C.check("a script's breakpoint", e and e["reason"] == "breakpoint" and
            e["hitBreakpointIds"] == [bp.id], e)
    bp.disable()
    # the console resumes: the client has to be told
    r = c.ok("evaluate", expression="si 2", context="repl")["result"]
    got = [c.event("stopped", "continued") for _ in range(2)]
    C.check("si at the console", "stopped at" in r and [g and g["event"] for g in got] ==
            ["continued", "stopped"], (r, got))
    r = c.ok("evaluate", expression="c", context="repl")["result"]
    e = c.event("stopped", "continued")
    C.check("c at the console", r.startswith("running") and e["event"] == "continued", (r, e))
    t.join(30)
    t = guest("i=0; while [ $i -lt 20000 ]; do i=$((i+1)); done")
    time.sleep(0.2)
    c.ok("pause", threadId=1)
    e = c.event("stopped", "continued")
    C.check("pause", e and e["event"] == "stopped" and e["reason"] == "pause", e)
    c.ok("evaluate", expression=f"b {ksym:#x}", context="repl")
    n = len(dbg.breakpoints)
    # a second client
    d = Client(server.address)
    r = d.request("initialize")
    C.check("a second client is refused", r and not r["success"] and "another client" in r["message"] and
            d.wait_closed(), r)
    C.check("the first one is not disturbed", c.ok("stackTrace", threadId=1)["totalFrames"] == 1)
    leave(c)
    C.check("the client's breakpoints go, also the console's; the script's stay", n == 2 and
            dbg.breakpoints == [bp], (n, dbg.breakpoints))
    bp.delete()
    t.join(60)
    C.check("the VM runs on after disconnect", not t.is_alive() and dbg.stop_info is None, dbg.stop_info)

    # stopped at attach
    dbg.interrupt()
    dbg.wait(30)
    s = dbg.stop_info
    c = Client(server.address)
    c.attach("launch")
    e = c.event("stopped", timeout=5)
    C.check("attached to a stopped VM", e and e["reason"] == "pause" and
            e["threadId"] == s.cpu.cpu_index + 1, e)
    c.close()
    ok = until(lambda: not server._sessions)
    C.check("it stays stopped when that client goes", ok and dbg.stop_info is s, dbg.stop_info)
    dbg.cont()
    c = Client(server.address)
    c.attach(stopOnEntry=True)
    e = c.event("stopped", timeout=5)
    C.check("stopOnEntry", e and e["reason"] == "pause", e)
    c.ok("disconnect", suspendDebuggee=True)
    c.wait_closed()
    C.check("suspendDebuggee", dbg.stop_info is not None, dbg.stop_info)
    dbg.cont()


def stepping(dbg, server):
    agent.put("/tmp/stepover", elf())
    agent.run("/tmp/stepover >/dev/null 2>&1 & sleep 0.3")
    c = Client(server.address)
    c.attach()
    parent = f"${WHO.lower()} == 1"

    def go_to(name, condition=parent):
        stopped = dbg.stop_info is not None     # before: a running VM can hit it at once
        c.ok("setInstructionBreakpoints", breakpoints=[
            {"instructionReference": f"{L[name]:#x}", "condition": condition}])
        if stopped:
            c.ok("continue", threadId=1)
        e = c.event("stopped")
        c.ok("setInstructionBreakpoints", breakpoints=[])
        return e["threadId"]
    th = go_to("work")
    want = [i.addr for i in dbg.insns(n=40) if i.addr <= L["work_end"]]
    got = []
    while len(got) < len(want):
        got.append(dbg.pc())
        c.ok("next", threadId=th)
        if (e := c.event("stopped")) is None or e["reason"] != "step" or e["threadId"] != th:
            break
    C.check("next goes through a function in a line", got == want, ([hex(x) for x in got], e))
    th = go_to("tail")
    sp = dbg.reg(SP)
    c.ok("stepOut", threadId=th)
    e = c.event("stopped")
    C.check("stepOut", e["reason"] == "step" and dbg.pc() == L["tail_ret"] and dbg.reg(SP) >= sp, e)

    def spin():
        th = go_to("thunked_ret")
        dbg.write(L["flag"], b"\1")
        return th

    def release():
        go_to("spin")
        dbg.write(L["flag"], b"\0")
    wrong = []
    for turn in range(10):
        th = spin() if turn == 0 else go_to("spin")
        cmd = "stepOut" if turn else "next"
        c.send(cmd, threadId=th)
        time.sleep(0.05 * (turn % 3))
        c.ok("pause", threadId=th)          # turn 0, 3, ...: right behind it
        e = c.event("stopped", timeout=10)
        if e is None or e["reason"] != "pause":
            wrong.append((turn, cmd, e))
    C.check("pause during next and stepOut", not wrong, wrong)
    wrong = []
    for turn in range(20):
        c.send("continue", threadId=th)
        c.ok("pause", threadId=th)
        if (c.event("stopped", timeout=5) or {}).get("reason") != "pause":
            wrong.append(turn)
    C.check("pause right behind a continue", not wrong, wrong)
    release()
    th = spin()
    c.send("next", threadId=th)
    time.sleep(0.2)
    r = [c.request("stackTrace", threadId=th), c.request("threads"), c.request("next", threadId=99)]
    C.check("while it steps: threads, but no stack", [x["success"] for x in r] == [False, True, False], r)

    # the connection drops in the middle of that step
    c.close()
    ok = until(lambda: not server._sessions)
    C.check("a client lost in the middle of a step: the VM runs", ok and dbg.stop_info is None and
            dbg.breakpoints == [], (dbg.stop_info, dbg.breakpoints))
    C.check("the guest answers", alive())
    c = Client(server.address)
    c.attach()
    release()
    th = go_to("work")
    c.send("next", threadId=th)
    c.send("next", threadId=th)
    c.send("stepIn", threadId=th)
    got = [c.event("stopped") for _ in range(3)]
    C.check("requests that do not wait for each other", all(g and g["reason"] == "step" for g in got), got)
    c.send("stepOut", threadId=th)
    seq = c.send("disconnect")
    C.check("disconnect right behind a step", c.response(seq)["success"] and c.wait_closed(), None)
    C.check("the VM runs after it", until(lambda: dbg.stop_info is None) and alive(), dbg.stop_info)
    left = []
    for turn in range(20):
        c = Client(server.address)
        c.attach(stopOnEntry=True)
        c.event("stopped")
        c.send("continue", threadId=1)
        c.close() if turn % 2 else leave(c)
        until(lambda: not server._sessions)
        time.sleep(0.05)
        left.append(dbg.stop_info)
    C.check("leaving right behind a continue: the VM runs, every time", left == [None] * 20, left)
    # a client whose breakpoint is being hit all the time leaves
    left = []
    for turn in range(10):
        c = Client(server.address)
        c.attach()
        c.ok("setInstructionBreakpoints", breakpoints=[
            {"instructionReference": f"{L[x]:#x}"} for x in ("fact", "leaf", "work")])
        time.sleep(0.01 * turn)
        c.close() if turn % 2 else leave(c)
        until(lambda: not server._sessions)
        time.sleep(0.05)
        left.append((dbg.stop_info, len(dbg.breakpoints)))
    C.check("leaving while its breakpoints are hit: the VM runs, every time", left == [(None, 0)] * 10,
            left)
    agent.run("killall stepover")


def arriving(dbg, server):
    """Steps onto the client's breakpoint, and one that changes its thread's vCPU."""
    agent.run(f"/tmp/stepover {' '.join(['x'] * opt.smp)} >/dev/null 2>&1 & sleep 0.3")
    c = Client(server.address)
    c.attach()
    parent = f"${WHO.lower()} == 1"

    def breakpoints(*names, **how):
        return [b["id"] for b in c.ok("setInstructionBreakpoints", breakpoints=[
            {"instructionReference": f"{L[n]:#x}", "condition": parent, **how} for n in names])["breakpoints"]]
    breakpoints("mwork")
    th = c.event("stopped")["threadId"]
    one, two = breakpoints("hop", "hop_ret")
    got = []
    while dbg.pc() != L["hop"] and len(got) < 10:
        c.ok("stepIn", threadId=th)
        got.append(c.event("stopped"))
    C.check("stepIn onto a breakpoint", got[-1]["reason"] == "instruction breakpoint" and
            got[-1]["hitBreakpointIds"] == [one] and
            all(g["reason"] == "step" for g in got[:-1]), got)
    c.ok("stepIn", threadId=th)
    e = c.event("stopped")
    C.check("stepIn leaves it", e["reason"] == "step" and dbg.pc() != L["hop"], e)
    # from its second level, where hop() is pinned to a vCPU, two moves before it returns
    level = {"x86_64": "$rdi", "aarch64": "$x0"}[arch]
    c.ok("setInstructionBreakpoints", breakpoints=[
        {"instructionReference": f"{L['hop']:#x}", "condition": f"{parent} and {level} == 1"}])
    c.ok("continue", threadId=th)
    th = c.event("stopped")["threadId"]
    c.ok("setInstructionBreakpoints", breakpoints=[])
    c.ok("stepOut", threadId=th)
    e = c.event("stopped", timeout=20) or {}
    moved = e.get("threadId") != th
    C.check("stepOut follows its thread to another vCPU", e.get("reason") == "step" and
            dbg.pc() == L["hop_in"] and (moved or opt.smp == 1) and
            e["threadId"] == dbg.stop_info.cpu.cpu_index + 1, (th, e, dbg.stop_info))
    # a hit condition counts an arrival once
    breakpoints("mwork")
    if dbg.stop_info is not None:
        c.ok("continue", threadId=th)
    th = c.event("stopped")["threadId"]
    three, = breakpoints("hop_ret", hitCondition="2")
    seen = []
    for _ in range(8):
        c.ok("next", threadId=th)
        e = c.event("stopped", timeout=20) or {}
        seen.append(e.get("reason"))
        if e.get("reason") != "step":
            break
        th = e["threadId"]
        if dbg.pc() == L["mwork_end"]:
            c.ok("continue", threadId=th)
            e = c.event("stopped", timeout=20) or {}
            seen.append(e.get("reason"))
            break
    C.check("a hit condition counts an arrival by a step once", seen[-1] == "instruction breakpoint" and
            len(seen) > 2 and e["hitBreakpointIds"] == [three] and dbg.pc() == L["hop_ret"], (seen, e))
    leave(c)
    C.check("the VM runs after that", dbg.stop_info is None, dbg.stop_info)
    agent.run("killall stepover")


def not_alone(dbg, server, ksym):
    """The client goes while the VM is at a stop that is not its own, or is."""
    def gone(c, how):
        if how == "drop":
            c.close()
        else:
            leave(c)
        return until(lambda: not server._sessions)
    for how in ("disconnect", "drop"):
        left = {}

        def case(name, make, stays):
            """make(client) brings the VM to a stop; what is left of it when the client has gone."""
            c = Client(server.address)
            c.attach()
            t = guest()
            tidy = make(c)
            e = c.event("stopped", timeout=20)
            s = dbg.stop_info
            ok = gone(c, how)
            time.sleep(0.05)
            left[name] = (e is not None and ok and (dbg.stop_info is s and s is not None if stays
                                                     else dbg.stop_info is None)) or (e, s, dbg.stop_info)
            if tidy is not None:
                tidy()
            if dbg.stop_info is not None:
                dbg.cont()
            t.join(30)

        def script_breakpoint(c):
            return dbg.breakpoint(ksym, kernel=True).delete

        def both(c):
            bp = dbg.breakpoint(ksym, kernel=True)
            c.ok("setInstructionBreakpoints", breakpoints=[{"instructionReference": f"{ksym:#x}"}])
            return bp.delete

        def callback(c):
            @panda.hook(ksym, kernel=True)
            def stopper(cpu, tb, h):
                stopper.disable()
                dbg.stop(cpu, "from a hook")

        def callback_too(c):
            callback(c)
            c.ok("setInstructionBreakpoints", breakpoints=[{"instructionReference": f"{ksym:#x}"}])

        def onto_script_breakpoint(c):
            """The client's own step arrives at it."""
            c.ok("setInstructionBreakpoints", breakpoints=[{"instructionReference": f"{ksym:#x}"}])
            th = c.event("stopped")["threadId"]
            at = dbg.pc()
            nxt = dbg.step().pc
            c.event("stopped")
            assert nxt != at
            bp = dbg.breakpoint(dbg.insns(n=2)[1].addr, kernel=True)
            c.ok("next", threadId=th)
            return bp.delete

        def script_step(c):
            c.ok("setInstructionBreakpoints", breakpoints=[{"instructionReference": f"{ksym:#x}"}])
            c.event("stopped")
            dbg.step()

        def own_breakpoint(c):
            c.ok("setInstructionBreakpoints", breakpoints=[{"instructionReference": f"{ksym:#x}"}])

        def own_deleted(c):
            """Hit, and then taken away before the client goes."""
            own_breakpoint(c)
            until(lambda: dbg.stop_info is not None)
            c.ok("setInstructionBreakpoints", breakpoints=[])

        def console_breakpoint(c):
            c.ok("evaluate", expression=f"b {ksym:#x}", context="repl")

        def own_step(c):
            own_breakpoint(c)
            c.ok("stepIn", threadId=c.event("stopped")["threadId"])

        def console_step(c):
            own_breakpoint(c)
            c.event("stopped")
            c.ok("evaluate", expression="si", context="repl")
        case("a script's breakpoint", script_breakpoint, True)
        case("a script's and the client's breakpoint", both, True)
        case("stop() in a callback", callback, True)
        case("stop() and the client's breakpoint", callback_too, True)
        case("a step onto a script's breakpoint", onto_script_breakpoint, True)
        case("a script's step()", script_step, True)
        case("a script's interrupt()", lambda c: dbg.interrupt() and None, True)
        case("its own breakpoint", own_breakpoint, False)
        case("its own breakpoint, deleted", own_deleted, False)
        case("its console's breakpoint", console_breakpoint, False)
        case("its own pause", lambda c: c.ok("pause", threadId=1) or None, False)
        case("its own step", own_step, False)
        case("its console's step", console_step, False)
        bad = {k: v for k, v in left.items() if v is not True}
        C.check(f"{how}: a stop that is not the client's alone stays, its own ends", not bad and
                len(left) == 13, bad)
    # gdb's own breakpoint: a stop that panda.dbg did not ask for
    c = Client(server.address)
    c.attach()
    panda.queue_main_loop_wait_fn(lambda: panda.libpanda.panda_stop(0))      # RUN_STATE_DEBUG
    e = c.event("stopped", timeout=10)
    leave(c)
    s = dbg.stop_info
    C.check("a stop from outside panda.dbg, as gdb's, stays", e and s is not None and
            s.kind.value == "external", (e, s))
    if s is not None:
        dbg.cont()
    C.check("the guest answers after all that", alive())


def stuck(dbg, server, ksym):
    from pandare2 import dap
    # it asks for much, at a stop of its own, and reads nothing
    c = Client(server.address, rcvbuf=4096)
    c.attach()
    c.ok("setInstructionBreakpoints", breakpoints=[{"instructionReference": f"{ksym:#x}"}])
    t = guest()
    c.event("stopped")
    limit, dap.SEND_TIMEOUT = dap.SEND_TIMEOUT, 2
    # stop reading: the reader thread blocks on the lock
    c.new.acquire()
    try:
        t0 = time.monotonic()
        try:
            for _ in range(60):
                c.send("readMemory", memoryReference=f"{ksym & ~0xfff:#x}", count=1 << 20)
        except OSError:
            pass
        ok = until(lambda: not server._sessions, 20)
        took = time.monotonic() - t0
    finally:
        c.new.release()
    t.join(30)
    C.check("a client that stops reading is disconnected, and the VM runs", ok and not t.is_alive() and
            dbg.stop_info is None and dbg.breakpoints == [], (ok, took, dbg.stop_info, dbg.breakpoints))
    c.close()

    # events alone, thousands, to a client that reads none: nothing waits for it
    def stops(n):
        ts = []
        for _ in range(n):
            dbg.interrupt()
            dbg.wait(10)
            t0 = time.perf_counter()
            dbg.step()
            dbg.cont()
            ts.append(time.perf_counter() - t0)
        return max(ts)
    c = Client(server.address, rcvbuf=4096)
    c.attach()
    with c.new:
        t = guest("i=0; while [ $i -lt 100000 ]; do i=$((i+1)); done")
        time.sleep(0.2)
        worst = stops(300)
        t.join(60)
        C.check("300 stops with a client that reads nothing", worst < 1 and not t.is_alive(), worst)
    dap.SEND_TIMEOUT = limit
    c.close()
    until(lambda: not server._sessions)


@panda.queue_blocking
def drive():
    try:
        m.revert(panda, agent)
        _, o = agent.run(f"grep ' {KSYM}$' /proc/kallsyms")
        ksym = int(o.split()[0], 16)
        C.check("dap is not imported before it is used", "pandare2.dap" not in sys.modules)
        dbg = panda.dbg
        server = dbg.serve_dap(port=0)
        C.check("a loopback address", server.address[0] == "127.0.0.1" and server.address[1] > 0, server)
        for part, args in ((framing, (server,)), (addresses, ()), (inspect, (server, ksym)),
                           (conditions, (server, ksym)), (script_stops, (server, ksym)),
                           (stepping, (server,)), (arriving, (server,)),
                           (not_alone, (server, ksym)), (stuck, (server, ksym))):
            t0 = time.monotonic()
            part(dbg, *args)
            print(f"{part.__name__}: {time.monotonic() - t0:.1f} s", flush=True)
        rc, o = agent.run("echo alive")
        C.check("the guest is alive at the end", rc == 0 and b"alive" in o, o)
        C.check("nothing is left of the clients", dbg.breakpoints == [] and dbg._listeners == [],
                (dbg.breakpoints, dbg._listeners))
        # the machine ends while a client waits in a step, at a stop that it made
        c = last["client"] = Client(server.address)
        c.attach(stopOnEntry=True)
        c.event("stopped")
    except Exception:
        import traceback
        C.check("no exception", False, traceback.format_exc())
    finally:
        panda.end_analysis()


panda.run()
if "client" in last:
    c = last["client"]
    e = c.event("terminated", timeout=5)
    C.check("terminated when the machine ends", e is not None, c.log[-3:])
    r = c.request("threads")
    C.check("then nothing to debug", r and not r["success"] and "ended" in r["message"], r)
    C.check("disconnect after the end", c.request("disconnect")["success"] and c.wait_closed(), None)
print("PYDBG-TIMING " + json.dumps(timing))
sys.exit(C.report(f"PYDBG_DAP {arch}"))
