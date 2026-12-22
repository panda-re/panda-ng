"""A small Debug Adapter Protocol client on a raw socket, for tests/pydbg_dap.py and pydbg_kvm.py."""
import json
import socket
import threading
import time


class Client:
    """One connection: request() sends and waits for the response, event() waits for an event."""

    def __init__(self, address, rcvbuf=None, read=True):
        self.sock = socket.socket(socket.AF_UNIX if isinstance(address, str) else socket.AF_INET,
                                  socket.SOCK_STREAM)
        if rcvbuf:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        self.sock.connect(address)
        if not isinstance(address, str):
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.seq = 0
        self.log = []               # every message, in order
        self.closed = False
        self.new = threading.Condition()
        self.taken = 0              # events before this index in log have been waited for
        self.thread = threading.Thread(target=self._read, daemon=True)
        if read:
            self.thread.start()

    def _read(self):
        f = self.sock.makefile("rb")
        try:
            while line := f.readline():
                assert line.startswith(b"Content-Length: ") and f.readline() == b"\r\n", line
                msg = json.loads(f.read(int(line[16:])))
                with self.new:
                    self.log.append(msg)
                    self.new.notify_all()
        except (OSError, ValueError):
            pass
        with self.new:
            self.closed = True
            self.new.notify_all()

    def send(self, command, **arguments):
        self.seq += 1
        data = json.dumps(dict(seq=self.seq, type="request", command=command, arguments=arguments)).encode()
        self.sock.sendall(b"Content-Length: %d\r\n\r\n%s" % (len(data), data))
        return self.seq

    def response(self, seq, timeout=30):
        def find():
            return next((m for m in self.log if m["type"] == "response" and m["request_seq"] == seq), None)
        with self.new:
            self.new.wait_for(lambda: find() or self.closed, timeout)
            return find()

    def request(self, command, **arguments):
        """The whole response, or None if the connection ended."""
        return self.response(self.send(command, **arguments))

    def ok(self, command, **arguments):
        """The body of a response that must be a success."""
        r = self.request(command, **arguments)
        if r is None or not r["success"]:
            raise AssertionError(f"{command} {arguments}: {r}")
        return r["body"]

    def event(self, *names, timeout=30):
        """The next event with one of the names, after the last one that this returned; None in time."""
        deadline = time.monotonic() + timeout
        with self.new:
            while True:
                for i in range(self.taken, len(self.log)):
                    if self.log[i]["type"] == "event" and self.log[i]["event"] in names:
                        self.taken = i + 1
                        return dict(self.log[i]["body"], event=self.log[i]["event"])
                left = deadline - time.monotonic()
                if self.closed or left <= 0:
                    return None
                self.new.wait(left)

    def events(self):
        with self.new:
            return [m["event"] for m in self.log if m["type"] == "event"]

    def attach(self, command="attach", **arguments):
        """initialize, attach and configurationDone; the capabilities."""
        caps = self.ok("initialize", adapterID="panda", clientID="test", supportsInvalidatedEvent=True)
        self.ok(command, **arguments)
        assert self.event("initialized", timeout=10) is not None
        self.ok("configurationDone")
        return caps

    def wait_closed(self, timeout=10):
        with self.new:
            return self.new.wait_for(lambda: self.closed, timeout)

    def close(self):
        """Drop the connection."""
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()
