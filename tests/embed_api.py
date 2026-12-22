"""The embedding API, as a host that drives the engine library itself uses it (Penguin does).

Run: panda-python tests/embed_api.py <dir>/busybox-<arch>.json [workdir]   (an image from tests/mkbusybox.py)

No pandare2 Panda object: the engine library (libqemu-system-<target>.so, from $PANDA_LIB or
pandare2's install) is dlopened through cffi, started with qemu_init(), and its main loop run
with qemu_main_loop() and qemu_cleanup(). The image's kernel boots an initramfs whose /init is
tests/programs/embed.c, which talks to the host through PANDA hypercalls:
- hypercall registration and dispatch: panda_register_guest_hypercall(MAGIC_AGENT) and
  panda_set_guest_hypercall_callback(); the callback's arguments are the guest's, and its answer
  (*ret) is the guest's return value;
- memory and registers from the callback, on the vCPU thread: panda_virtual_memory_read_external()
  reads a string from the guest, panda_virtual_memory_write_external() writes bytes the guest sums,
  and panda_read_guest_reg() (gdb register numbers) agrees with the callback's argument;
- the round trip: a hypercall answered from Python, timed (gated at MAX_RT_US);
- snapshots: panda_schedule_snapshot() saves, the guest changes memory, a scheduled load brings
  the saved memory back (the guest sees its counter as at the save);
- QMP events: panda_qmp_emit_event() reaches a QMP client on a -qmp socket, with its data; a
  payload that is not a JSON object is dropped; bursts from the vCPU thread and from two host
  threads at once all arrive, each thread's events in the order it emitted them;
- the end of a run: qemu_system_shutdown_request() from the callback ends qemu_main_loop().
"""
import base64
import json
import os
import shutil
import socket
import struct
import sys
import threading
import tempfile
import time

from cffi import FFI

from testlib import Checks, progress, skip_undeclared
from mkbusybox import cpio_newc

PANDA_TEST = dict(area="api", tier="guest", fixture="busybox", arches=["x86_64", "aarch64"], timeout=600)

MAGIC_AGENT = 0x50416774
REGVAL = 0x1234567890abcdef
HELLO = b"embedding API, guest memory\0"
ECHO = bytes(range(0x30, 0x40))
NLOOP = 5000
NBURST = 300            # QMP events emitted back to back by each of BURST_THREADS threads
BURST_THREADS = 3       # the vCPU thread and two host threads
MAX_RT_US = 500         # generous: a loaded CI runner, a Python callback
SHUTDOWN_CAUSE_HOST_QMP_QUIT = 2
TIMEOUT = 300

# QEMU target, and the gdb register number of the hypercall argument that holds REGVAL (the
# callback's a4: x86_64 r8, aarch64 x4)
TARGETS = {"x86_64": ("x86_64", 8), "aarch64": ("aarch64", 4)}

CDEF = """
typedef _Bool bool;
typedef struct CPUState CPUState;
typedef uint64_t target_ulong;
typedef int (*panda_guest_hypercall_cb_t)(CPUState *cs, uint64_t nr, uint64_t a0, uint64_t a1,
    uint64_t a2, uint64_t a3, uint64_t a4, uint64_t a5, uint64_t *ret, void *opaque);
void panda_set_guest_hypercall_callback(panda_guest_hypercall_cb_t cb, void *opaque);
void panda_register_guest_hypercall(uint64_t nr);
bool panda_guest_hypercall_registered(uint64_t nr);
int panda_virtual_memory_read_external(CPUState *env, target_ulong addr, char *buf, int len);
int panda_virtual_memory_write_external(CPUState *env, target_ulong addr, char *buf, int len);
int panda_read_guest_reg(CPUState *cs, int regnum, uint8_t *buf, int buf_len);
void panda_schedule_snapshot(const char *name, bool load);
void panda_qmp_emit_event(const char *name, const char *data_json);
void qemu_init(int argc, char **argv);
int qemu_main_loop(void);
void qemu_cleanup(int status);
void bql_lock_impl(const char *file, int line);
void bql_unlock(void);
bool bql_locked(void);
void qemu_system_shutdown_request(int reason);
"""


def engine_lib(target):
    name = f"libqemu-system-{target}.so"
    env = os.environ.get("PANDA_LIB")
    dirs = [env if os.path.isdir(env) else os.path.dirname(env)] if env else []
    if not dirs:
        from pandare2 import panda as pp
        dirs = [d for d in (os.path.join(pp._WHEEL_DATA, "lib") if pp._WHEEL_DATA else None,
                            pp._ENGINE_LIB_DIR) if d]
    for d in dirs:
        for n in (name, f"libpanda-{target}-softmmu.so"):
            if os.path.isfile(os.path.join(d, n)):
                return os.path.join(d, n)
    sys.exit(f"no {name} in {', '.join(dirs)}: set $PANDA_LIB")


def empty_qcow2(path, size=1 << 20):
    """An empty qcow2 (version 2, 64 KiB clusters): somewhere for internal snapshots to go."""
    c = 1 << 16
    hdr = struct.pack(">4sIQIIQIIQQIIQ", b"QFI\xfb", 2, 0, 0, 16, size, 0, 1, 3 * c, c, 1, 0, 0)
    img = bytearray(4 * c)
    img[:len(hdr)] = hdr
    struct.pack_into(">Q", img, c, 2 * c)                   # refcount table -> block at cluster 2
    struct.pack_into(">4H", img, 2 * c, 1, 1, 1, 1)         # clusters 0-3 in use; L1 at 3 is zero
    with open(path, "wb") as f:
        f.write(img)


class Qmp(threading.Thread):
    """A QMP client on a unix socket: negotiates, then collects every event."""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.path, self.events, self.ready, self.error = path, [], threading.Event(), None
        self.cv = threading.Condition()

    def run(self):
        try:
            s = socket.socket(socket.AF_UNIX)
            for _ in range(600):
                try:
                    s.connect(self.path)
                    break
                except OSError:
                    time.sleep(0.05)
            f = s.makefile("rwb", buffering=0)
            json.loads(f.readline())                        # greeting
            f.write(b'{"execute": "qmp_capabilities"}\n')
            while True:
                msg = json.loads(f.readline())
                if "return" in msg:
                    self.ready.set()
                elif "event" in msg:
                    with self.cv:
                        self.events.append(msg)
                        self.cv.notify_all()
        except Exception as e:                              # the socket closes at the end
            self.error = f"{type(e).__name__}: {e}"
            self.ready.set()

    def names(self):
        with self.cv:
            return [e["event"] for e in self.events]

    def burst(self):
        """The burst's events, as (thread, number), in the order they arrived."""
        with self.cv:
            return [(e["data"]["thread"], e["data"]["n"]) for e in self.events
                    if e["event"] == "PANDA_EMBED_BURST"]


def main():
    image, work = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else None)
    skip_undeclared(image, PANDA_TEST)
    cfg = json.load(open(image))
    arch = cfg["arch"]
    target, regnum = TARGETS[arch]
    work = work or os.path.join(os.path.dirname(os.path.abspath(image)), "embed_api")
    os.makedirs(work, exist_ok=True)
    C = Checks(arch)

    from embed_programs import PROGRAMS
    initrd = os.path.join(work, f"embed-{arch}.initrd")
    entries = [(d, 0o40755, b"") for d in ("dev", "proc", "sys", "tmp")]
    entries.append(("init", 0o100755, base64.b64decode(PROGRAMS[arch])))
    with open(initrd, "wb") as f:
        f.write(cpio_newc(entries))
    snapdisk = os.path.join(work, "snapshots.qcow2")
    empty_qcow2(snapdisk)
    # A unix socket's path has at most 107 bytes: not under the work directory
    sockdir = tempfile.mkdtemp(prefix="embed", dir="/tmp" if os.path.isdir("/tmp") else None)
    qmp_path = os.path.join(sockdir, "qmp.sock")

    # The image's machine and kernel; our initramfs, no disk but the snapshot store
    a = list(cfg["extra_args"])
    a[a.index("-initrd") + 1] = initrd
    argv = [f"qemu-system-{target}", "-m", "256M", *a,
            "-drive", f"if=none,id=snapshots,format=qcow2,file={snapdisk}",
            "-qmp", f"unix:{qmp_path},server=on,wait=off",
            "-serial", f"file:{os.path.join(work, 'console.log')}", "-monitor", "none"]

    lib_path = engine_lib(target)
    # Firmware from the engine's prefix (an embedder passes -L: the library's default is relative to
    # the program that loaded it)
    firmware = os.path.join(os.path.dirname(os.path.dirname(lib_path)), "share", "qemu")
    argv[1:1] = ["-L", firmware]
    progress(f"{lib_path}: {' '.join(argv)}")
    ffi = FFI()
    ffi.cdef(CDEF)
    lib = ffi.dlopen(lib_path, os.RTLD_NOW | os.RTLD_GLOBAL)
    qmp = Qmp(qmp_path)
    st = dict(phase="start", rt=[], bql=set(), regs=None, mem=None, echo=None, loop=None,
              n=0, ev_t=None, done=False, threads=set())

    def end():
        if not st["done"]:
            st["done"] = True
            lib.qemu_system_shutdown_request(SHUTDOWN_CAUSE_HOST_QMP_QUIT)

    @ffi.callback("panda_guest_hypercall_cb_t")
    def on_hypercall(cpu, nr, magic, op, x, y, z, a5, ret, opaque):
        try:
            return dispatch(cpu, nr, magic, op, x, y, z, ret)
        except Exception as e:
            C.check("callback raised nothing", False, f"{type(e).__name__}: {e}")
            end()
            return 0

    def emit_burst(thread):
        for n in range(NBURST):
            lib.panda_qmp_emit_event(b"PANDA_EMBED_BURST", b'{"thread": %d, "n": %d}' % (thread, n))

    def dispatch(cpu, nr, magic, op, x, y, z, ret):
        if nr != MAGIC_AGENT or magic != MAGIC_AGENT:
            return 1                                        # not ours: the engine goes on
        st["bql"].add(bool(lib.bql_locked()))
        st["threads"].add(threading.get_ident())
        r = 0
        if op == 1:                                         # HELLO
            buf = ffi.new("char[]", len(HELLO))
            rc = lib.panda_virtual_memory_read_external(cpu, x, buf, len(HELLO))
            st["mem"] = (rc, ffi.buffer(buf)[:])
            reg = ffi.new("uint8_t[16]")
            n = lib.panda_read_guest_reg(cpu, regnum, reg, 16)
            st["regs"] = (n, int.from_bytes(ffi.buffer(reg)[:n], "little") if n > 0 else None, z)
            echo = ffi.new("char[]", ECHO)
            st["echo_rc"] = lib.panda_virtual_memory_write_external(cpu, x + 64, echo, len(ECHO))
            r = 0x600D
        elif op == 2:                                       # ECHO
            st["echo"] = (x, y)
        elif op == 3:                                       # LOOP
            if x == 2**64 - 1:
                r = NLOOP
                st["t0"] = time.perf_counter()
            else:
                r = x + 1
        elif op == 4:                                       # LOOPDONE
            st["loop"] = (x, (time.perf_counter() - st["t0"]) / NLOOP * 1e6)
        elif op == 5:                                       # SAVE
            qmp.ready.wait(30)                              # SAVED watches its events
            st["phase"] = "saving"
            st["resumes"] = qmp.names().count("RESUME")
            lib.panda_schedule_snapshot(b"embed", False)
        elif op == 6:                                       # SAVED: the VM resumed after the save
            r = int(st["phase"] != "saving" or qmp.names().count("RESUME") > st["resumes"])
            if r and st["phase"] == "saving":
                st["phase"] = "saved"
        elif op == 7:                                       # AFTER
            if st["phase"] == "saved":
                st["after1"] = x
                st["phase"] = "loading"
                lib.panda_schedule_snapshot(b"embed", True)
            elif st["phase"] == "loading":
                st["after2"] = x
                st["phase"] = "restored"
        elif op == 8:                                       # WAIT
            r = int(st["phase"] == "restored")
        elif op == 9:                                       # EVENT
            n0 = len(qmp.events)
            st["ev_t"] = (time.monotonic(), n0)
            lib.panda_qmp_emit_event(b"PANDA_EMBED_TEST", b"[1, 2]")       # dropped: not an object
            lib.panda_qmp_emit_event(b"PANDA_EMBED_TEST", b'{"n": 7, "s": "ok"}')
            lib.panda_qmp_emit_event(b"PANDA_EMBED_TEST_EMPTY", ffi.NULL)
            for t in range(1, BURST_THREADS):
                threading.Thread(target=emit_burst, args=(t,), daemon=True).start()
            emit_burst(0)
        elif op == 10:                                      # EVSEEN
            names = qmp.names()[st["ev_t"][1]:]
            if "PANDA_EMBED_TEST_EMPTY" in names and names.count("PANDA_EMBED_BURST") >= NBURST * BURST_THREADS:
                r = 1
            elif time.monotonic() - st["ev_t"][0] > 20:
                r = 2
        elif op == 11:                                      # END
            end()
        else:
            C.check("known op", False, f"op {op}")
        ret[0] = r
        return 0

    lib.panda_set_guest_hypercall_callback(on_hypercall, ffi.NULL)
    lib.panda_register_guest_hypercall(MAGIC_AGENT)
    C.check("hypercall registered", lib.panda_guest_hypercall_registered(MAGIC_AGENT))

    keep = [ffi.new("char[]", s.encode()) for s in argv]
    cargv = ffi.new("char *[]", keep + [ffi.NULL])
    lib.qemu_init(len(argv), cargv)
    qmp.start()
    timer = threading.Timer(TIMEOUT, lambda: (C.check("finished in time", False, f"{TIMEOUT}s"), end()))
    timer.daemon = True
    timer.start()
    # As Penguin does: qemu_init returns holding the BQL; the main loop runs with it held.
    if not lib.bql_locked():
        lib.bql_lock_impl(b"embed_api.py", 0)
    t0 = time.monotonic()
    rc = lib.qemu_main_loop()
    lib.qemu_cleanup(rc)
    timer.cancel()
    shutil.rmtree(sockdir, ignore_errors=True)
    progress(f"main loop returned {rc} after {time.monotonic() - t0:.1f}s")

    C.check("the run ended through shutdown_request", st["done"])
    mrc, mem = st["mem"] or (None, None)
    C.check("memory read from the callback", mrc == 0 and mem == HELLO, f"rc {mrc}, {mem!r}")
    n, val, arg = st["regs"] or (None, None, None)
    C.check("register read agrees with the argument", n == 8 and val == REGVAL == arg,
            f"{n} bytes, {val!r}, argument {arg!r}")
    C.check("memory write from the callback", st.get("echo_rc") == 0 and st["echo"] == (sum(ECHO), 0x600D),
            f"rc {st.get('echo_rc')}, guest saw {st['echo']}")
    bad, us = st["loop"] or (None, None)
    C.check("set the return value", bad == 0, f"{bad} wrong of {NLOOP}")
    C.check(f"round trip under {MAX_RT_US} us", us is not None and us < MAX_RT_US, f"{us}")
    if us is not None:
        progress(f"round trip {us:.2f} us ({NLOOP} hypercalls)")
    progress(f"BQL held in the callback: {sorted(st['bql'])}")
    C.check("snapshot load restores memory", st.get("after1") == 1 and st.get("after2") == 1
            and st["phase"] not in ("saving", "saved", "loading"),
            f"phase {st['phase']}, counter {st.get('after1')} then {st.get('after2')}")
    evs = [e for e in qmp.events if e["event"].startswith("PANDA_EMBED_TEST")]
    C.check("QMP client negotiated", qmp.ready.is_set() and qmp.events, qmp.error or "")
    C.check("QMP event with data", any(e["event"] == "PANDA_EMBED_TEST" and e.get("data") == {"n": 7, "s": "ok"}
                                       and "timestamp" in e for e in evs), f"{evs}")
    C.check("QMP event without data", any(e["event"] == "PANDA_EMBED_TEST_EMPTY" and "data" not in e
                                          for e in evs), f"{evs}")
    C.check("a non-object payload is dropped", sum(e["event"] == "PANDA_EMBED_TEST" for e in evs) == 1, f"{evs}")
    burst = qmp.burst()
    C.check("every event of the bursts arrives once",
            sorted(burst) == [(t, n) for t in range(BURST_THREADS) for n in range(NBURST)],
            f"{len(burst)} events, {len(set(burst))} distinct, of {NBURST * BURST_THREADS}")
    for t in range(BURST_THREADS):
        got = [n for thread, n in burst if thread == t]
        back = [(a, b) for a, b in zip(got, got[1:]) if b < a]
        C.check(f"events of {'the vCPU thread' if t == 0 else f'host thread {t}'} arrive in order", not back,
                f"{len(back)} of {len(got)} before an earlier one, first {back[:3]}")
    progress(f"burst: {sum(a[0] != b[0] for a, b in zip(burst, burst[1:]))} switches between threads")
    sys.exit(C.report(f"embedding API on {arch}"))


if __name__ == "__main__":
    main()
