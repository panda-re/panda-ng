"""VNC: no server unless a run asks for a display; a password-protected server works.

Run: panda-python tests/vnc.py

The engine is built with VNC. Without a display option QEMU would open a VNC server on
localhost:5900+, so pandare2 passes -display none when the arguments name no display. Each case
runs in a child process (one machine per process), on x86_64's firmware (no image):
- none: a run with no display option listens on no TCP port;
- password: -vnc with password-secret= (VNC authentication, which needs DES from the crypto
  backend) starts, offers RFB 3.8 with VNC authentication, sends a 16-byte challenge and rejects a
  wrong response.
"""
import os
import socket
import subprocess
import sys
import threading
import time

from testlib import Checks

PANDA_TEST = dict(area="engine", tier="harness", arches=["x86_64"], args=[], timeout=300)


def listening_ports():
    """The TCP ports this process listens on (/proc/net/tcp{,6} sockets whose inode is ours)."""
    mine = set()
    for fd in os.listdir("/proc/self/fd"):
        try:
            link = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            continue
        if link.startswith("socket:["):
            mine.add(link[8:-1])
    ports = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            rows = open(table).read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            f = row.split()
            if f[3] == "0A" and f[9] in mine:               # LISTEN
                ports.add(int(f[1].split(":")[1], 16))
    return ports


def free_display():
    for d in range(50, 100):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", 5900 + d))
                return d
            except OSError:
                continue
    raise RuntimeError("no free VNC port in 5950-5999")


def recv(s, n):
    data = b""
    while len(data) < n:
        chunk = s.recv(n - len(data))
        if not chunk:
            break
        data += chunk
    return data


def child(case):
    from pandare2 import Panda
    extra = ["-nodefaults"]
    if case == "password":
        disp = free_display()
        extra += ["-object", "secret,id=vncpw,data=embedding",
                  "-vnc", f"127.0.0.1:{disp},password-secret=vncpw"]
    panda = Panda(arch="x86_64", mem="64M", os_version="linux-64-generic", extra_args=extra)
    out = {}

    def probe():
        time.sleep(3)                                       # the firmware is running by now
        try:
            out["ports"] = sorted(listening_ports())
            if case == "password":
                with socket.create_connection(("127.0.0.1", 5900 + disp), timeout=10) as s:
                    out["version"] = recv(s, 12)
                    s.sendall(b"RFB 003.008\n")
                    n = recv(s, 1)[0]
                    out["types"] = list(recv(s, n))
                    s.sendall(bytes([2]))                   # VNC authentication
                    out["challenge"] = len(recv(s, 16))
                    s.sendall(bytes(16))                    # a wrong response
                    out["result"] = int.from_bytes(recv(s, 4), "big")
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"
        panda.end_analysis()

    threading.Thread(target=probe, daemon=True).start()
    panda.run()
    print("CHILD", repr(out), flush=True)


def main():
    if len(sys.argv) > 1:
        return child(sys.argv[1])
    C = Checks("x86_64")
    res = {}
    for case in ("none", "password"):
        p = subprocess.run([sys.executable, os.path.abspath(__file__), case], capture_output=True,
                           text=True, timeout=240)
        lines = [ln for ln in p.stdout.splitlines() if ln.startswith("CHILD ")]
        res[case] = eval(lines[-1][6:]) if lines else {"error": f"rc {p.returncode}: {p.stderr[-2000:]}"}
        print(f"{case}: {res[case]}", flush=True)
    none, pw = res["none"], res["password"]
    C.check("no display option: no listening port", "error" not in none and none.get("ports") == [],
            f"{none}")
    C.check("-vnc with a password starts", "error" not in pw and pw.get("version") == b"RFB 003.008\n", f"{pw}")
    C.check("only VNC authentication offered", pw.get("types") == [2], f"{pw.get('types')}")
    C.check("challenge sent", pw.get("challenge") == 16, f"{pw.get('challenge')}")
    C.check("a wrong response is refused", pw.get("result") == 1, f"{pw.get('result')}")
    sys.exit(C.report("VNC"))


if __name__ == "__main__":
    main()
