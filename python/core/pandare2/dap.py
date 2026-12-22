'''
A Debug Adapter Protocol server on panda.dbg, for editors: dbg.serve_dap().

    server = panda.dbg.serve_dap()              # 127.0.0.1:4711
    server = panda.dbg.serve_dap(path="/run/user/1000/panda.sock")
    panda.run()

The editor attaches to the running script and debugs the whole guest: a thread is a vCPU, and a
stop stops all of them. Call stacks, source files and breakpoints on lines come from dbg.symbols
(dapframes.py): where it has nothing, a call stack is one frame, the pc, and the editor works in its
disassembly view. docs/guides/python.md has the editors' settings.

A stop is a stop for the client whoever made it: its own breakpoints, a script's, dbg.stop() in a
callback, or an attached gdb. When the client goes, by a disconnect or because the connection drops,
its breakpoints go too and the VM runs on. It stays stopped if it was at a stop when the client
attached, or is at one that is not the client's alone: a script's breakpoint, stop(), step or
interrupt(), or gdb's.

Security: whoever can connect runs Python in this process (`evaluate`). So the server listens on a
loopback address or a Unix socket of mode 0600 unless told otherwise, and a connection is dropped at
the first byte that is not DAP's framing, such as the request line of a web page's HTTP request.

Threads: each connection has one that reads (and answers what is quick) and one that writes; an
attached client has another that steps, resumes and evaluates. Events come on panda.dbg's listener
thread, and are only queued there. So a client that is slow or stuck holds up no vCPU and not the main
loop; one that takes no output for SEND_TIMEOUT seconds is disconnected.
'''
import base64
import collections
import errno
import ipaddress
import itertools
import json
import os
import queue
import re
import select
import socket
import stat
import sys
import threading
import time

from . import dapframes
from .dbg import StopKind   # everything else is on the Debugger, its public side only

HEADER = re.compile(rb"Content-Length: (\d{1,8})\r\n\r\n")
PARTIAL = re.compile(rb"Content-Length: \d{0,8}(\r(\n\r?)?)?")
MAX_HEADER = 32
MAX_BODY = 4 << 20          # of a message from the client
MAX_PENDING = 32 << 20      # queued for the client
MAX_MEMORY = 2 << 20        # one readMemory
MAX_INSNS = 20000           # one disassemble
MAX_RESULT = 1 << 20        # characters of one evaluate's output
HELLO_TIMEOUT = 10          # seconds from the connection to its initialize request
SEND_TIMEOUT = 30
STEP_TIMEOUT = 2            # an instruction that takes longer waits for an interrupt
MAX_CONNECTIONS = 8
STACK_WORDS = 32
STACK = 15                  # the stack's scope; the others are the register groups', from 0


class Refused(Exception):
    '''A request's error response.'''


class _Drop(Exception):
    '''The connection ends.'''


class Server:
    '''What dbg.serve_dap() returns. `address` is (host, port), or the Unix socket's path.'''

    def __init__(self, dbg, port, host, path, allow_remote):
        self.dbg = dbg
        self._path = path
        self._sock = _unix_socket(path) if path is not None else _tcp_socket(host, port, allow_remote)
        self.address = path if path is not None else self._sock.getsockname()[:2]
        self._changed = threading.Condition()
        self._session = None        # the attached client's
        self._sessions = set()
        self._closed = False
        threading.Thread(target=self._accept, name="panda.dbg dap", daemon=True).start()

    def __repr__(self):
        where = self.address if self._path is not None else "%s:%d" % self.address
        return f"<dap.Server on {where}{' closed' if self._closed else ''}>"

    def close(self):
        '''Stop listening, and disconnect the client as if it had asked to.'''
        with self._changed:
            if self._closed:
                return
            self._closed = True
            sessions = list(self._sessions)
        try:
            self._sock.shutdown(socket.SHUT_RDWR)       # wakes accept()
        except OSError:
            pass
        self._sock.close()
        if self._path is not None:
            _unlink(self._path)
        for s in sessions:
            s.drop()
        for s in sessions:
            s.join(10)

    def _accept(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError as e:
                if self._closed or e.errno in (errno.EBADF, errno.EINVAL):
                    return
                time.sleep(0.1)         # e.g. out of file descriptors
                continue
            with self._changed:
                if self._closed or len(self._sessions) >= MAX_CONNECTIONS:
                    conn.close()
                    continue
                session = Session(self, conn)
                self._sessions.add(session)
            session.start()

    def claim(self, session):
        '''Make this session the client's; not while there is another, unless that one is leaving.'''
        def free():
            return self._session is None
        with self._changed:
            # a client that lost its connection can be back before the server has seen it go
            if not self._changed.wait_for(free, 1) and not (
                    self._session.leaving and self._changed.wait_for(free, 10)):
                raise Refused("another client is attached to this machine")
            self._session = session

    def release(self, session):
        with self._changed:
            self._sessions.discard(session)
            if self._session is session:
                self._session = None
            self._changed.notify_all()


def _tcp_socket(host, port, allow_remote):
    family, kind, proto, _, where = socket.getaddrinfo(host or None, port, type=socket.SOCK_STREAM,
                                                       flags=socket.AI_PASSIVE)[0]
    if not ipaddress.ip_address(where[0].split("%")[0]).is_loopback and not allow_remote:
        raise ValueError(f"serve_dap: {host!r} is not a loopback address. Everyone who can reach it "
                         "could run code as you; pass allow_remote=True if that is what you want")
    sock = socket.socket(family, kind, proto)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(where)
        sock.listen(4)
    except BaseException:
        sock.close()
        raise
    return sock


def _unix_socket(path):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        os.fchmod(sock.fileno(), 0o600)     # bind() makes the file with this mode: never wider
        try:
            sock.bind(path)
        except OSError as e:
            if e.errno != errno.EADDRINUSE or not _stale(path):
                raise
            os.unlink(path)
            sock.bind(path)
        os.chmod(path, 0o600)
        sock.listen(4)
    except BaseException:
        sock.close()
        raise
    return sock


def _stale(path):
    '''Whether path is a socket that nothing listens on: left by a process that died.'''
    if not stat.S_ISSOCK(os.lstat(path).st_mode):
        return False
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        try:
            s.connect(path)
        except ConnectionRefusedError:
            return True
    return False


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


class Session:
    '''One connection.'''

    def __init__(self, server, conn):
        self.server, self.dbg = server, server.dbg
        self.conn = conn
        self.leaving = False
        self._buf = b""
        self._orderly = False                   # the client got its last answer
        self._deadline = time.monotonic() + HELLO_TIMEOUT      # until initialize
        # the writer's
        self._seq = itertools.count(1)
        self._out = collections.deque()
        self._pending = 0
        self._gone = False                      # nothing more is sent
        self._ready = threading.Condition()
        # the client's
        self._client = None                     # initialize's arguments
        self._attached = False
        self._was_stopped = False
        self._stop_on_entry = False
        self._configured = False
        self._listener = None
        self._breakpoints = {}                  # (address, condition, hit condition) -> Breakpoint
        self._scope = {}
        # the worker's
        self._jobs = queue.SimpleQueue()
        self._undone = 0                        # jobs queued or running
        self._resumes = 0                       # those that resume the VM
        self._worker = None
        self._own = threading.Lock()            # held: guards _quiet
        self._quiet = False                     # the next continued event is a request's own
        self._finished = threading.Event()
        self._reader = threading.Thread(target=self._read_loop, name="panda.dbg dap reader", daemon=True)
        self._writer = threading.Thread(target=self._write_loop, name="panda.dbg dap writer", daemon=True)

    def start(self):
        if self.conn.family != socket.AF_UNIX:
            self.conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self._writer.start()
        self._reader.start()

    def join(self, timeout):
        if threading.current_thread() not in (self._reader, self._worker):
            self._finished.wait(timeout)

    # ---- the connection
    def drop(self):
        '''End the connection, from any thread; the reader cleans up.'''
        with self._ready:
            self._gone = True
            self._ready.notify_all()
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _read_loop(self):
        try:
            while self._request(self._message()):
                pass
            self._orderly = True
        except (_Drop, OSError):
            pass
        except Exception:
            import traceback
            traceback.print_exc()
        finally:
            try:
                self._leave()
            finally:
                self._flush(1)
                if self._orderly:
                    self._linger()
                self.drop()
                self._writer.join()
                self.conn.close()
                self.server.release(self)
                self._finished.set()

    def _linger(self):
        '''Let the client read the last answer: closing with its data unread would throw that away.'''
        try:
            self.conn.shutdown(socket.SHUT_WR)
            self._deadline = time.monotonic() + 0.5
            while True:
                self._buf = b""
                self._more()
        except (_Drop, OSError):
            pass

    def _more(self):
        poll = select.poll()
        poll.register(self.conn, select.POLLIN)
        left = None
        if self._deadline is not None:
            left = (self._deadline - time.monotonic()) * 1000
        if left is not None and left <= 0 or not poll.poll(left):
            raise _Drop
        data = self.conn.recv(1 << 16)
        if not data:
            raise _Drop
        self._buf += data

    def _message(self):
        '''The next message; anything that is not DAP's framing ends the connection.'''
        while (head := HEADER.match(self._buf)) is None:
            if len(self._buf) > MAX_HEADER or not (
                    b"Content-Length: ".startswith(self._buf) or PARTIAL.fullmatch(self._buf)):
                raise _Drop
            self._more()
        size = int(head[1])
        if size > MAX_BODY:
            raise _Drop
        parts, have = [self._buf[head.end():]], len(self._buf) - head.end()
        while have < size:
            self._buf = b""
            self._more()
            parts.append(self._buf)
            have += len(self._buf)
        data = b"".join(parts)
        self._buf = data[size:]
        try:
            msg = json.loads(data[:size])
        except (ValueError, RecursionError):
            raise _Drop from None
        if not isinstance(msg, dict) or msg.get("type") != "request" or \
                type(msg.get("seq")) is not int or not isinstance(msg.get("command"), str):
            raise _Drop
        return msg

    def _send(self, kind, **what):
        with self._ready:
            if self._gone:
                return
            data = json.dumps({"seq": next(self._seq), "type": kind, **what}).encode()
            self._out.append(b"Content-Length: %d\r\n\r\n%s" % (len(data), data))
            self._pending += len(data)
            stuck = self._pending > MAX_PENDING
            self._ready.notify_all()
        if stuck:
            self.drop()

    def _write_loop(self):
        poll = select.poll()
        poll.register(self.conn, select.POLLOUT)
        while True:
            with self._ready:
                self._ready.wait_for(lambda: self._out or self._gone)
                if self._gone:
                    return
                data = self._out[0]
            left = memoryview(data)
            while left:
                try:
                    if not poll.poll(SEND_TIMEOUT * 1000):
                        self.drop()
                        return
                    left = left[self.conn.send(left, socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL):]
                except BlockingIOError:
                    continue
                except (OSError, ValueError):
                    self.drop()
                    return
            with self._ready:
                self._out.popleft()
                self._pending -= len(data)
                self._ready.notify_all()

    def _flush(self, timeout):
        with self._ready:
            self._ready.wait_for(lambda: self._gone or not self._out, timeout)

    def _event(self, name, **body):
        self._send("event", event=name, body=body)

    def _respond(self, req, body=None):
        self._send("response", request_seq=req["seq"], command=req["command"], success=True,
                   body=body or {})

    def _fail(self, req, why):
        self._send("response", request_seq=req["seq"], command=req["command"], success=False,
                   message=why, body={"error": {"id": 1, "format": why, "showUser": False}})

    def _say(self, text, category="console"):
        self._event("output", category=category, output=text + "\n")

    # ---- requests
    def _request(self, req):
        '''Answer one; False after the last.'''
        name, args = req["command"], req.get("arguments") or {}
        try:
            if name not in REQUESTS:
                raise Refused(f"{name}: not supported")
            if not isinstance(args, dict):
                raise Refused(f"{name}: bad arguments")
            if self._client is None and name != "initialize":
                raise Refused("initialize comes first")
            if not self._attached and name in NEED_ATTACH:
                raise Refused(f"{name}: not attached")
            if self.dbg.ended and name in NEED_ATTACH:
                raise Refused("the machine has ended")
            answer = REQUESTS[name](self, req, args)
        except Exception as e:
            self._fail(req, _why(name, e))
            # a client that was refused goes; one that made a mistake may go on
            return not (name == "initialize" and self._client is None)
        if answer is not LATER:
            body, after = answer if isinstance(answer, tuple) else (answer, None)
            self._respond(req, body)
            if after is not None:
                after()
        return name != "disconnect"

    def _initialize(self, req, args):
        if self._client is not None:
            raise Refused("already initialized")
        self.server.claim(self)
        self._client, self._deadline = args, None
        dbg = self.dbg
        yes = ["supportsConfigurationDoneRequest", "supportsEvaluateForHovers", "supportsSetVariable",
               "supportsReadMemoryRequest", "supportsWriteMemoryRequest", "supportsSteppingGranularity",
               "supportSuspendDebuggee"]
        if dbg.can_disassemble:
            yes.append("supportsDisassembleRequest")
        if dbg.can_break:
            yes += ["supportsInstructionBreakpoints", "supportsConditionalBreakpoints",
                    "supportsHitConditionalBreakpoints"]
        return dict.fromkeys(yes, True)

    def _attach(self, req, args):
        if self._attached:
            raise Refused("already attached")
        if self.dbg.ended:
            raise Refused("the machine has ended")
        self._was_stopped = self.dbg.stop_info is not None
        self._stop_on_entry = bool(args.get("stopOnEntry"))
        self._attached = True
        self._worker = threading.Thread(target=self._work, name="panda.dbg dap worker", daemon=True)
        self._worker.start()
        return {}, lambda: self._event("initialized")

    def _configuration_done(self, req, args):
        if self._configured:
            raise Refused("already configured")
        self._configured = True

        def begin():
            self._listener = self.dbg.listen(self._on_stopped, self._on_continued, self._on_ended,
                                             current=True)
            if self._stop_on_entry:
                self.dbg.interrupt()
        return {}, begin

    def _disconnect(self, req, args):
        self._leave(bool(args.get("suspendDebuggee")))
        return {}

    def _threads(self, req, args):
        return {"threads": [{"id": c.cpu_index + 1, "name": f"vCPU {c.cpu_index}"}
                            for c in self.dbg.cpus()]}

    def _stack_trace(self, req, args):
        self._stopped()
        return dapframes.stack_trace(self, self._cpu(args.get("threadId")), args)

    def _scopes(self, req, args):
        self._stopped()
        outer = dapframes.frame(self, args.get("frameId"))
        if outer:
            return dapframes.scopes(outer[1], args["frameId"])
        cpu = self._cpu(args.get("frameId"))
        base = cpu.cpu_index * 16 + 1
        scopes = [{"name": f"Registers: {name}", "presentationHint": "registers", "expensive": False,
                   "variablesReference": base + i, "namedVariables": len(regs)}
                  for i, (name, regs) in enumerate(self.dbg.reg_groups(cpu).items())]
        scopes.append({"name": "Stack", "variablesReference": base + STACK, "expensive": False,
                       "namedVariables": STACK_WORDS})
        return {"scopes": scopes}

    def _group(self, ref):
        '''(vCPU, group's name, its registers) of a variablesReference; the stack's are None.'''
        ref = _int(ref, "variablesReference") - 1
        cpu, i = self._cpu(ref // 16 + 1), ref % 16
        if i == STACK:
            return cpu, "stack", None
        groups = list(self.dbg.reg_groups(cpu).items())
        if i >= len(groups):
            raise Refused("no such variables")
        return cpu, *groups[i]

    def _variables(self, req, args):
        self._stopped()
        outer = dapframes.variables(self, args)
        if outer:
            return outer
        cpu, name, regs = self._group(args.get("variablesReference"))
        out = []
        if regs is None:
            sp, word = self.dbg.sp(cpu), self.dbg.word(cpu)
            data = self.dbg.read_some(sp, STACK_WORDS * word, cpu)
            order = self.dbg.panda.endianness
            for at in range(0, STACK_WORDS * word, word):
                raw = data[at:at + word]
                out.append({"name": f"+{at:#04x}", "variablesReference": 0,
                            "value": f"{int.from_bytes(raw, order):#0{2 * word + 2}x}"
                            if len(raw) == word else "unreadable",
                            "memoryReference": self._ref(sp + at, cpu),
                            "presentationHint": {"attributes": ["readOnly"]}})
        else:
            for i, r in enumerate(regs):
                var = {"name": r.name, "value": _hex(r), "type": f"{8 * r.size}-bit register",
                       "variablesReference": 0, "evaluateName": "$" + r.name.lower()}
                if name == "general" or r is regs[0] and name == "special":
                    var["memoryReference"] = self._ref(r.value, cpu)
                else:
                    var["presentationHint"] = {"attributes": ["readOnly"]}
                out.append(var)
        if args.get("filter") == "indexed":
            out = []
        start = args.get("start") or 0
        return {"variables": out[start:start + args["count"] if args.get("count") else None]}

    def _set_variable(self, req, args):
        self._stopped()
        cpu, _, regs = self._group(args.get("variablesReference"))
        name = args.get("name")
        if regs is None or name not in [r.name for r in regs]:
            raise Refused(f"can't set {name}")
        try:
            value = int(str(args.get("value")).strip(), 0)
        except ValueError:
            raise Refused(f"not a number: {args.get('value')!r}") from None
        pc = self.dbg.pc(cpu)
        self.dbg.set_reg(name, value, cpu)
        reg = next(r for g in self.dbg.reg_groups(cpu).values() for r in g if r.name == name)
        moved = self.dbg.pc(cpu) != pc and self._client.get("supportsInvalidatedEvent")
        return ({"value": _hex(reg), "variablesReference": 0},
                (lambda: self._event("invalidated", areas=["all"])) if moved else None)

    def _read_memory(self, req, args):
        self._stopped()
        addr, cpu = self._address(args.get("memoryReference"), args.get("offset"))
        count = _int(args.get("count"), "count")
        if not 0 <= count <= MAX_MEMORY:
            raise Refused(f"readMemory: at most {MAX_MEMORY} bytes at once")
        data = self.dbg.read_some(addr, count, cpu) if count else b""
        body = {"address": f"{addr:#x}", "data": base64.b64encode(data).decode()}
        if len(data) < count:
            body["unreadableBytes"] = count - len(data)
        return body

    def _write_memory(self, req, args):
        self._stopped()
        addr, cpu = self._address(args.get("memoryReference"), args.get("offset"))
        try:
            data = base64.b64decode(args.get("data", ""), validate=True)
        except (TypeError, ValueError):
            raise Refused("writeMemory: data is not base64") from None
        # all of it or nothing, unless the client takes less
        there = len(self.dbg.read_some(addr, len(data), cpu)) if data else 0
        if there < len(data) and not (args.get("allowPartial") and there):
            raise Refused(f"writeMemory: can't write {len(data)} bytes at {addr:#x}")
        if there:
            self.dbg.write(addr, data[:there], cpu)
        return {"bytesWritten": there}

    def _disassemble(self, req, args):
        self._stopped()
        addr, cpu = self._address(args.get("memoryReference"), args.get("offset"))
        first = _int(args.get("instructionOffset") or 0, "instructionOffset")
        count = _int(args.get("instructionCount"), "instructionCount")
        if not 0 <= count <= MAX_INSNS or abs(first) > MAX_INSNS:
            raise Refused(f"disassemble: at most {MAX_INSNS} instructions")
        before, after = max(0, -first), max(0, first + count)
        found = []
        for n in (after, 0):            # at addr nothing may be readable, but before it
            try:
                found = self.dbg.insns(addr, n, before=before, cpu=cpu)
                break
            except ValueError:
                pass
        ahead = [i for i in found if i.addr < addr][-before:] if before else []
        rows = [self._row(i, cpu) for i in ahead]
        # what can't be read, or decoded back to, still takes its rows
        step = 1 if self.dbg.panda.arch_name in ("x86_64", "i386") else 4
        at = ahead[0].addr if ahead else addr
        rows = [self._row(max(0, at - step * k), cpu) for k in range(before - len(ahead), 0, -1)] + rows
        rest = [i for i in found if i.addr >= addr]
        rows += [self._row(i, cpu) for i in rest]
        at = rest[-1].addr + len(rest[-1].raw) if rest else addr
        rows += [self._row(at + step * k, cpu) for k in range(after - len(rest))]
        skip = max(0, first)
        return {"instructions": rows[skip:skip + count]}

    @staticmethod
    def _row(i, cpu):
        if isinstance(i, int):
            return {"address": f"{i:#x}", "instruction": "??", "presentationHint": "invalid"}
        return {"address": f"{i.addr:#x}", "instruction": i.text, "instructionBytes": i.raw.hex(" ")}

    # ---- breakpoints
    def _set_instruction_breakpoints(self, req, args):
        wanted, answer = {}, []
        asked = args.get("breakpoints")
        if not isinstance(asked, list):
            raise Refused("setInstructionBreakpoints: no list of breakpoints")
        for b in asked:
            try:
                addr = self._address(b.get("instructionReference"), b.get("offset"))[0]
                key = (addr, b.get("condition") or None, b.get("hitCondition") or None)
                bp = wanted.get(key) or self._breakpoints.get(key)
                if bp is None:
                    bp = self.dbg.breakpoint(addr, cond=self._cond(*key[1:]))
                wanted[key] = bp
                answer.append({"id": bp.id, "verified": True, "instructionReference": f"{addr:#x}"})
            except Exception as e:
                answer.append({"verified": False, "message": _why("breakpoint", e)})
        for key, bp in self._breakpoints.items():
            if key not in wanted:
                bp.delete()
        self._breakpoints = wanted
        return {"breakpoints": answer}

    def _cond(self, condition, hit_condition):
        '''breakpoint()'s cond. A condition that raises stops the VM, as in gdb, and says why.'''
        test, hits = None, None
        if condition is not None:
            dbg = self.dbg
            test = dbg.condition(condition, dict(dbg=dbg, panda=dbg.panda))
            if dbg.cpus():                      # not before the machine starts
                for name in re.findall(r"\$(\w+)", condition):
                    dbg.eval("$" + name)        # an unknown register: refused here
        if hit_condition is not None:
            m = re.fullmatch(r"\s*(==|>=|<=|>|<|=|%)?\s*(\d+)\s*", str(hit_condition))
            if m is None or m[1] == "%" and not int(m[2]):
                raise Refused(f"hit condition {hit_condition!r}: N, or one of == > >= < <= % and N")
            n = int(m[2])
            hits = {">": n.__lt__, ">=": n.__le__, "<": n.__gt__, "<=": n.__ge__,
                    "%": lambda count: count % n == 0}.get(m[1], n.__eq__)
        if test is None and hits is None:
            return None
        counter = itertools.count(1)

        def cond(cpu):
            if test is not None:
                try:
                    if not test(cpu):
                        return False
                except Exception as e:
                    self._say(f"breakpoint condition {condition!r}: {type(e).__name__}: {e}", "stderr")
                    return True
            return hits is None or hits(next(counter))
        return cond

    def _set_breakpoints(self, req, args):
        return dapframes.set_breakpoints(self, args)

    def _set_exception_breakpoints(self, req, args):
        if args.get("filters") or args.get("filterOptions"):
            raise Refused("no exception filters")
        return {}

    # ---- running (on the worker, so that pause and disconnect are always answered)
    def _job(self, job, resumes=0):
        with self._ready:
            self._undone += 1
            self._resumes += resumes
        self._jobs.put((job, resumes))
        return LATER

    def _work(self):
        while (item := self._jobs.get()) is not None:
            job, resumes = item
            try:
                if not self.leaving:
                    job()
            finally:
                with self._ready:
                    self._undone -= 1
                    self._resumes -= resumes
                    self._ready.notify_all()

    def _resume(self, req, op, body=None):
        def job():
            try:
                self._stopped()
            except Exception as e:
                self._fail(req, _why(req["command"], e))
                return
            with self._own:
                self._quiet = True
            self._respond(req, body)
            try:
                op()
            except Exception as e:
                with self._own:
                    self._quiet = False
                if self.dbg.ended or self.leaving:
                    return
                self._say(_why(req["command"], e), "stderr")
                s = self.dbg.stop_info
                if s is not None:
                    self._on_stopped(s)         # the client took the VM to be running
        return self._job(job, resumes=1)

    def _continue(self, req, args):
        return self._resume(req, self.dbg.cont, {"allThreadsContinued": True})

    def _step_in(self, req, args):
        cpu = self._cpu(args.get("threadId"))
        return self._resume(req, lambda: self.dbg.step(cpu=cpu, timeout=STEP_TIMEOUT))

    def _next(self, req, args):
        return self._over_or_out(req, args, self.dbg.next)

    def _step_out(self, req, args):
        return self._over_or_out(req, args, self.dbg.finish)

    def _over_or_out(self, req, args, fn):
        if not self.dbg.can_step_over:
            raise Refused(f"{req['command']}: not on this machine (it needs TCG, and x86_64, i386, "
                          "aarch64 or arm)")
        cpu = self._cpu(args.get("threadId"))
        return self._resume(req, lambda: fn(cpu=cpu))

    def _pause(self, req, args):
        def pause():
            self.dbg.interrupt()
            # a step that was asked for before this and has not begun would miss it
            until = time.monotonic() + 2
            while self._resumes and time.monotonic() < until:
                time.sleep(0.002)
                self.dbg.interrupt()
            self.dbg.interrupt()        # it was a continue
        return {}, pause

    # ---- evaluate
    def _evaluate(self, req, args):
        text, how = args.get("expression"), args.get("context") or "repl"
        if not isinstance(text, str):
            raise Refused("evaluate: no expression")
        frame = args.get("frameId")
        if type(frame) is int and frame >= dapframes.FRAME:
            if "$" in text or how == "hover":       # they would be the innermost frame's
                raise Refused("only the top frame's registers can be used in an expression")
            frame %= dapframes.FRAME
        if how == "hover":
            self._stopped()
            cpu = self._cpu(frame) if frame is not None else self.dbg.cpu
            name = text.strip().lstrip("$").upper()
            for g in self.dbg.reg_groups(cpu).values():
                for r in g:
                    if r.name.upper() == name:
                        return {"result": _hex(r), "variablesReference": 0,
                                "memoryReference": self._ref(r.value, cpu)}
            raise Refused(f"{text}: not a register")

        def job():
            try:
                if how != "repl":
                    self._stopped()
                cpu = self._cpu(frame) if frame is not None and self.dbg.stop_info else None
                with self.dbg.focus(cpu):
                    result = self._run(text) if how == "repl" else self._watch(text)
                if len(result) > MAX_RESULT:
                    result = result[:MAX_RESULT] + "\n(cut)"
                self._respond(req, {"result": result, "variablesReference": 0})
            except BaseException as e:          # SystemExit too: this is not the script's thread
                self._fail(req, _why("", e))
        return self._job(job)

    def _names(self):
        self._scope.update(dbg=self.dbg, panda=self.dbg.panda, cpu=self.dbg.cpu, stop=self.dbg.stop_info)
        return self._scope

    def _watch(self, text):
        value = self.dbg.eval(text, self._names())
        return f"{value:#x}" if type(value) is int else repr(value)

    def _run(self, text):
        '''One line or block at the prompt: dbg.cmd()'s shorthand, else Python. What it prints.'''
        scope = self._names()
        with _Capture() as out:
            if self.dbg.is_cmd(text):
                said = self.dbg.cmd(text, scope, timeout=0)     # c does not wait for the next stop
                if said is not None:
                    print(said)
            else:
                try:
                    code = compile(text, "<console>", "eval")
                except SyntaxError:
                    exec(compile(text, "<console>", "exec"), scope)
                else:
                    value = eval(code, scope)
                    if value is not None:
                        print(repr(value))
        return out.text().rstrip("\n")

    # ---- events: panda.dbg's listener thread
    def _on_stopped(self, s):
        body = {"threadId": s.cpu.cpu_index + 1, "allThreadsStopped": True}
        ours = {b.id for b in self._breakpoints.values()}
        if s.breakpoints:
            body["reason"] = "instruction breakpoint" if ours & set(s.hit_ids) else "breakpoint"
            body["hitBreakpointIds"] = list(s.hit_ids)
        elif s.kind is StopKind.STEP:
            body["reason"] = "step"
        else:
            body["reason"] = "pause"
            if s.kind is StopKind.CALLBACK:
                body["description"] = body["text"] = f"Stopped by a script: {s.reason}"
            elif s.kind is StopKind.EXTERNAL:
                body["description"] = "Stopped by gdb or the monitor"
        self._event("stopped", **body)

    def _on_continued(self, cpu):
        with self._own:
            quiet, self._quiet = self._quiet, False
        if not quiet:       # the response to the client's own request says it already
            self._event("continued", threadId=1 if cpu is None else cpu.cpu_index + 1,
                        allThreadsContinued=cpu is None)

    def _on_ended(self):
        self._event("terminated")
        self._flush(0.5)

    # ---- leaving
    def _leave(self, suspend=False):
        '''The client goes: end what it runs, delete its breakpoints, and resume the VM from a stop
        of its own.'''
        if self.leaving:
            return
        dbg = self.dbg
        self.leaving = True
        if self._listener is not None:
            self._listener.remove()
        if not self._attached:
            return
        # A step in progress ends at once. A console command that is stuck in Python is left behind.
        until, stopping = time.monotonic() + 5, False
        while self._undone and time.monotonic() < until and not dbg.ended:
            stopping = dbg.interrupt()
            with self._ready:
                self._ready.wait_for(lambda: not self._undone, 0.01)
        self._jobs.put(None)
        if dbg.ended:
            return
        mine = list(self._breakpoints.values()) + dapframes.all_breakpoints(self)
        mine += [b for b in dbg.breakpoints if b.thread is self._worker and b not in mine]
        self._breakpoints = {}
        for b in mine:
            b.delete()
        if stopping:                # it was a continue: the VM is about to stop
            dbg.wait(2)
        if suspend or self._was_stopped:
            return
        self._go()
        if mine:            # a breakpoint that a vCPU was hitting as it was deleted
            dbg.wait(0.2)
            self._go()

    def _made(self, s):
        '''Whether the stop is this client's alone: its breakpoints', or its step's or pause's.'''
        by = {b.thread for b in s.breakpoints} | s.threads
        return bool(by) and not s.callbacks and by <= {self._reader, self._worker}

    def _go(self):
        s = self.dbg.stop_info
        try:
            if s is not None and self._made(s):
                self.dbg.cont()
        except (RuntimeError, TimeoutError):    # someone else resumed it, or the machine ended
            pass

    # ---- what the requests name
    def _stopped(self):
        # on the reader, also not between the steps of what the worker runs
        busy = self._resumes and threading.current_thread() is not self._worker
        if self.dbg.stop_info is None or busy:
            raise Refused("the VM is running")

    def _cpu(self, number):
        number = _int(number, "thread or frame")
        for c in self.dbg.cpus():
            if c.cpu_index == number - 1:
                return c
        raise Refused(f"no thread {number}")

    def _ref(self, addr, cpu):
        '''An address as this vCPU sees it: plain for the vCPU that stopped, else with its index.'''
        s = self.dbg.stop_info
        return f"{addr:#x}" + ("" if s is None or cpu.cpu_index == s.cpu.cpu_index else
                               f"@{cpu.cpu_index}")

    def _address(self, ref, offset):
        '''(address, vCPU) of a memoryReference: _ref()'s, or any number.'''
        m = re.fullmatch(r"\s*(0[xX][0-9a-fA-F]+|\d+)(?:@(\d+))?\s*", str(ref))
        if m is None:
            raise Refused(f"not an address: {ref!r}")
        cpu = self.dbg.cpu if m[2] is None else self._cpu(int(m[2]) + 1)
        addr = int(m[1], 0) + _int(offset or 0, "offset")
        if not 0 <= addr < 1 << 64:
            raise Refused(f"not an address: {ref} + {offset}")
        return addr, cpu


LATER = object()        # the answer of a request that the worker answers
REQUESTS = {
    "initialize": Session._initialize, "attach": Session._attach, "launch": Session._attach,
    "configurationDone": Session._configuration_done, "disconnect": Session._disconnect,
    "threads": Session._threads, "stackTrace": Session._stack_trace, "scopes": Session._scopes,
    "variables": Session._variables, "setVariable": Session._set_variable,
    "evaluate": Session._evaluate, "readMemory": Session._read_memory,
    "writeMemory": Session._write_memory, "disassemble": Session._disassemble,
    "setInstructionBreakpoints": Session._set_instruction_breakpoints,
    "setBreakpoints": Session._set_breakpoints,
    "setExceptionBreakpoints": Session._set_exception_breakpoints,
    "continue": Session._continue, "pause": Session._pause, "next": Session._next,
    "stepIn": Session._step_in, "stepOut": Session._step_out,
}
NEED_ATTACH = set(REQUESTS) - {"initialize", "attach", "launch", "disconnect"}


def _why(what, e):
    if isinstance(e, (Refused, NotImplementedError)):
        return str(e)
    text = f"{type(e).__name__}: {e}"
    return f"{what}: {text}" if what else text


def _int(value, what):
    if type(value) is not int:
        raise Refused(f"{what}: not a number: {value!r}")
    return value


def _hex(reg):
    return f"{reg.value:#0{2 * reg.size + 2}x}"


class _Capture:
    '''sys.stdout for this thread alone; what other threads print goes where it went.'''
    lock = threading.Lock()
    threads = {}            # ident -> pieces
    real = None

    def __enter__(self):
        self.pieces = []
        with self.lock:
            if not self.threads:
                _Capture.real, sys.stdout = sys.stdout, self
            self.threads[threading.get_ident()] = self.pieces
        return self

    def __exit__(self, *exc):
        with self.lock:
            del self.threads[threading.get_ident()]
            if not self.threads and isinstance(sys.stdout, _Capture):
                sys.stdout = self.real

    def text(self):
        return "".join(self.pieces)

    def write(self, text):
        mine = self.threads.get(threading.get_ident())
        if mine is None:
            return self.real.write(text)
        mine.append(text)
        return len(text)

    def flush(self):
        if threading.get_ident() not in self.threads:
            self.real.flush()

    def isatty(self):
        return threading.get_ident() not in self.threads and self.real.isatty()

    def __getattr__(self, name):
        return getattr(self.real, name)
