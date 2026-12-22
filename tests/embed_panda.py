"""Panda(host_args=[...]) and the embedding API: a host with its own QEMU command line, on pandare2.

Run: panda-python tests/embed_panda.py <dir>/busybox-<arch>.json [workdir]   (an image from tests/mkbusybox.py)

The pandare2 side of tests/embed_api.py, with its guest (tests/programs/embed.c as /init). Each
case is a Panda of its own, in a child process:
- tcg, kvm: a @panda.hypercall handler answers the guest and reads and writes its memory; the round
  trip (gated at MAX_RT_US); and, through panda.ffi and panda.libpanda, the embedding API
  (system/panda-embed.h): registers by GDB number, a snapshot saved on the main loop and a scheduled
  load that restores memory, an event and a command to and from a QMP client on the host's own -qmp
  socket, an MMIO region that answers reads and writes;
- callback: the same with the engine's single hypercall callback
  (panda_set_guest_hypercall_callback), and the arguments given after the constructor.
The kvm case needs an image of the host's arch and /dev/kvm; without them it prints SKIP.
tests/hypercall_accel.py covers @panda.hypercall itself, with an exception in a handler.
"""
import base64
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

from testlib import Checks, progress, skip_undeclared
from embed_api import ECHO, HELLO, MAGIC_AGENT, NLOOP, REGVAL, TARGETS, Qmp, empty_qcow2
from mkbusybox import cpio_newc

PANDA_TEST = dict(area="api", tier="guest", fixture="busybox", arches=["x86_64", "aarch64"], timeout=900)

MAX_RT_US = 500         # generous: a loaded CI runner
TIMEOUT = 240           # a case's run
MMIO = 0x7fff0000       # nothing there on pc or virt with 256 MiB
CASES = ["tcg", "kvm", "callback"]


def host_argv(cfg, work, sockdir, kvm):
    """The machine as a host builds it: the image's kernel and options, embed.c as /init."""
    from embed_programs import PROGRAMS
    initrd = os.path.join(work, "embed.initrd")
    entries = [(d, 0o40755, b"") for d in ("dev", "proc", "sys", "tmp")]
    entries.append(("init", 0o100755, base64.b64decode(PROGRAMS[cfg["arch"]])))
    with open(initrd, "wb") as f:
        f.write(cpio_newc(entries))
    disk = os.path.join(work, "snapshots.qcow2")
    empty_qcow2(disk)
    a = list(cfg["extra_args"])
    a[a.index("-initrd") + 1] = initrd
    if kvm:
        a += ["-accel", "kvm"]
        if "-cpu" in a:
            a[a.index("-cpu") + 1] = "host"
    a += ["-m", "256M", "-drive", f"if=none,id=snapshots,format=qcow2,file={disk}",
          "-serial", f"file:{os.path.join(work, 'console.log')}", "-monitor", "none"]
    for name in ("events", "commands"):
        a += ["-qmp", f"unix:{sockdir}/{name},server=on,wait=off"]
    return a


def qmp_command(path, command, arguments):
    """One QMP command on a connection of its own: the reply."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(30)
        s.connect(path)
        f = s.makefile("rwb", buffering=0)
        f.readline()                                        # greeting
        reply = {}
        for msg in ({"execute": "qmp_capabilities"}, {"execute": command, "arguments": arguments, "id": 1}):
            f.write(json.dumps(msg).encode() + b"\n")
            while "return" not in reply and "error" not in reply:
                reply = json.loads(f.readline() or b'{"error": "closed"}')
            last, reply = reply, {}
        return last


def run_case(case, image, work):
    from pandare2 import Panda
    cfg = json.load(open(image))
    arch = cfg["arch"]
    regnum = TARGETS[arch][1]
    C = Checks(f"{arch} {case}")
    # A unix socket's path has at most 107 bytes: not under the work directory
    sockdir = tempfile.mkdtemp(prefix="embed", dir="/tmp" if os.path.isdir("/tmp") else None)
    argv = host_argv(cfg, work, sockdir, case == "kvm")
    if case == "callback":      # the command line that a host completes after it made the Panda
        panda = Panda(arch=arch, host_args=[])
        panda.panda_args += ["-L", panda.biospath, *argv]
    else:
        panda = Panda(arch=arch, host_args=argv)
        panda.panda_args += ["-L", panda.biospath]
    ffi, lib = panda.ffi, panda.libpanda
    progress(f"{case}: {' '.join(panda.panda_args)}")
    qmp = Qmp(f"{sockdir}/events")
    st = dict(phase="start", after=[], mmio=[], commands=[], errors=[])

    # The guest's access to a device, from the host (panda.physical_memory_read is for RAM only).
    # Its attributes, a struct of 8 bytes, go as an integer: cffi can't pass bit-fields by value.
    access = ffi.cast("uint32_t(*)(void *, uint64_t, uint64_t, void *, uint64_t, bool)",
                      ffi.addressof(lib, "address_space_rw"))

    def mmio(offset, size, data=None):
        buf = ffi.new("char[]", data or size)
        rc = access(ffi.addressof(lib, "address_space_memory"), MMIO + offset, 0, buf, size, data is not None)
        return ffi.buffer(buf, size)[:] if rc == 0 else f"error {rc}"

    def callback(ctype, **kw):
        """A C callback whose exception fails the test."""
        def onerror(kind, e, tb):
            st["errors"].append(repr(e))
            panda.end_analysis()
        return ffi.callback(ctype, onerror=onerror, **kw)

    def read_reg(cpu, n):
        buf = ffi.new("uint8_t[16]")
        size = lib.panda_read_guest_reg(cpu, n, buf, 16)
        return bytes(ffi.buffer(buf)[:size]) if size > 0 else None

    def command_client():
        try:
            st["reply"] = qmp_command(f"{sockdir}/commands", "panda-embed-test", {"n": 3})
            st["unknown"] = qmp_command(f"{sockdir}/commands", "panda-embed-none", {})
        except Exception as e:
            st["reply"] = {"error": repr(e)}
        st["client_done"] = True

    def save():
        st["saved"] = lib.panda_save_snapshot(b"embed")
        st["phase"] = "saved"

    def answer(cpu, op, x, y, z):
        """What tests/programs/embed.c's hypercall op gets."""
        if op == 1:                                         # HELLO
            st["mem"] = panda.virtual_memory_read(cpu, x, len(HELLO))
            reg = read_reg(cpu, regnum) or b""
            st["reg"] = (len(reg), int.from_bytes(reg, "little"), z)
            st["write_reg"] = (lib.panda_write_guest_reg(cpu, regnum, reg, len(reg)) == 0,
                               lib.panda_write_guest_reg(cpu, 100000, reg, len(reg)) == 0, read_reg(cpu, 100000))
            panda.virtual_memory_write(cpu, x + 64, ECHO)
            st["mmio_read"] = mmio(4, 4)
            mmio(8, 4, b"\x01\x02\x03\x04")
            return 0x600D
        if op == 2:                                         # ECHO
            st["echo"] = (x, y)
        elif op == 3:                                       # LOOP
            if x == 2**64 - 1:
                st["t0"] = time.perf_counter()
                return NLOOP
            return x + 1
        elif op == 4:                                       # LOOPDONE
            st["loop"] = (x, (time.perf_counter() - st["t0"]) / NLOOP * 1e6)
        elif op == 5:                                       # SAVE
            st["phase"] = "saving"
            panda.queue_main_loop_wait_fn(save)
        elif op == 6:                                       # SAVED
            return int(st["phase"] != "saving")
        elif op == 7:                                       # AFTER: twice, before and after the load
            st["after"].append(x)
            if st["phase"] == "saved":
                st["phase"] = "loading"
                lib.panda_schedule_snapshot(b"embed", True)
            else:
                st["phase"] = "restored"
        elif op == 8:                                       # WAIT
            return int(st["phase"] == "restored")
        elif op == 9:                                       # EVENT
            qmp.ready.wait(30)
            st["event_t"] = time.monotonic()
            threading.Thread(target=command_client, daemon=True).start()
            lib.panda_qmp_emit_event(b"PANDA_EMBED_TEST", b'{"n": 7, "s": "ok"}')
            lib.panda_qmp_emit_event(b"PANDA_EMBED_TEST", b'{"n": 8}')
            lib.panda_qmp_emit_event(b"PANDA_EMBED_TEST_EMPTY", ffi.NULL)
        elif op == 10:                                      # EVSEEN
            seen = sum(n.startswith("PANDA_EMBED") for n in qmp.names()) == 3 and st.get("client_done")
            return 1 if seen else 2 if time.monotonic() - st["event_t"] > 20 else 0
        elif op == 11:                                      # END
            st["ended"] = True
            panda.end_analysis()
        else:
            C.check("known op", False, f"op {op}")
        return 0

    if case == "callback":
        @callback("panda_guest_hypercall_cb_t", error=1)
        def on_hypercall(cpu, nr, magic, op, x, y, z, a5, ret, opaque):
            ret[0] = answer(cpu, op, x, y, z)
            return 0
        lib.panda_set_guest_hypercall_callback(on_hypercall, ffi.NULL)
        lib.panda_register_guest_hypercall(MAGIC_AGENT)
    else:
        @panda.hypercall(MAGIC_AGENT)
        def agent(cpu):
            # The magic is argument 1 (0 is the number)
            panda.guest.set_retval(cpu, answer(cpu, *(int(panda.arch.get_arg(cpu, i, convention="syscall"))
                                                      for i in range(2, 6))))
    C.check("pandare2 adds no console or monitor", panda.serial_console is None and panda.monitor is None)

    @callback("panda_qmp_cb_t")
    def on_command(command, args, result, opaque):
        command = ffi.string(command).decode()
        st["commands"].append((command, json.loads(ffi.string(args))))
        if command != "panda-embed-test":
            return False
        result[0] = lib.strdup(b'{"twice": 6}')             # the engine frees it
        return True
    lib.panda_set_qmp_callback(on_command, ffi.NULL)

    @callback("panda_mmio_read_cb_t")
    def on_read(addr, size, opaque):
        return 0x11223344 + addr

    @callback("panda_mmio_write_cb_t")
    def on_write(addr, value, size, opaque):
        st["mmio"].append((addr, value, size))

    @panda.cb_after_machine_init
    def ready(cpu):
        st["region"] = lib.panda_add_mmio_region(MMIO, 4096, b"embed-test", on_read, on_write, ffi.NULL)
        qmp.start()

    def late():
        st["late"] = True
        panda.end_analysis()
    timer = threading.Timer(TIMEOUT, late)
    timer.daemon = True
    timer.start()
    error = None
    try:
        panda.run()
    except Exception as e:
        error = e
    timer.cancel()
    shutil.rmtree(sockdir, ignore_errors=True)
    C.check("finished in time", not st.get("late"), f"{TIMEOUT}s, {st}")
    C.check("run() returned", error is None and st.get("ended"), repr(error))
    C.check("no callback raised", not st["errors"], st["errors"])
    C.check("accelerator", panda.accel == ("kvm" if case == "kvm" else "tcg"), panda.accel)
    C.check("memory read", st.get("mem") == HELLO, st.get("mem"))
    C.check("a register read agrees with the argument", st.get("reg") == (8, REGVAL, REGVAL), st.get("reg"))
    C.check("a register write, and a wrong number refused", st.get("write_reg") == (True, False, None),
            st.get("write_reg"))
    C.check("memory write", st.get("echo") == (sum(ECHO), 0x600D), st.get("echo"))
    bad, us = st.get("loop", (None, None))
    C.check("return values", bad == 0, f"{bad} wrong of {NLOOP}")
    C.check(f"round trip under {MAX_RT_US} us", us is not None and us < MAX_RT_US, us)
    if us is not None:
        progress(f"{case}: round trip {us:.2f} us ({NLOOP} hypercalls)")
    C.check("snapshot save, and a load that restores memory", st.get("saved") is True and st["after"] == [1, 1]
            and st["phase"] == "restored", f"{st.get('saved')}, counters {st['after']}, {st['phase']}")
    # In any order: events sent together don't keep theirs
    evs = sorted((e["event"], json.dumps(e.get("data"))) for e in qmp.events if e["event"].startswith("PANDA_EMBED"))
    C.check("QMP events", evs == [("PANDA_EMBED_TEST", '{"n": 7, "s": "ok"}'), ("PANDA_EMBED_TEST", '{"n": 8}'),
                                  ("PANDA_EMBED_TEST_EMPTY", "null")], evs)
    C.check("QMP command answered", st.get("reply", {}).get("return") == {"twice": 6}
            and st["commands"][:1] == [("panda-embed-test", {"n": 3})], f"{st.get('reply')}, {st['commands']}")
    C.check("QMP command declined", st.get("unknown", {}).get("error", {}).get("class") == "CommandNotFound",
            st.get("unknown"))
    C.check("MMIO region", st.get("region") == 0, st.get("region"))
    C.check("MMIO read", st.get("mmio_read") == (0x11223348).to_bytes(4, "little"), st.get("mmio_read"))
    C.check("MMIO write", st["mmio"] == [(8, 0x04030201, 4)], st["mmio"])
    return C.report(f"embed_panda: {case} on {arch}")


def no_kvm(arch):
    """Why this host can't run arch's image under KVM, or None."""
    host = {"amd64": "x86_64", "arm64": "aarch64"}.get(platform.machine().lower(), platform.machine())
    if host != arch:
        return f"the host is {host}"
    return None if os.access("/dev/kvm", os.R_OK | os.W_OK) else "no access to /dev/kvm"


def main():
    if sys.argv[1] == "--case":
        sys.exit(run_case(*sys.argv[2:5]))
    image = os.path.abspath(sys.argv[1])
    skip_undeclared(image, PANDA_TEST)
    arch = json.load(open(image))["arch"]
    base = sys.argv[2] if len(sys.argv) > 2 else os.path.join(os.path.dirname(image), "embed_panda")
    failed = []
    for case in CASES:
        why = no_kvm(arch) if case == "kvm" else None
        if why:
            print(f"SKIP {case}: {why}", flush=True)
            continue
        work = os.path.join(os.path.abspath(base), case)
        os.makedirs(work, exist_ok=True)
        try:
            rc = subprocess.run([sys.executable, "-u", os.path.abspath(__file__), "--case", case, image, work],
                                timeout=TIMEOUT + 60).returncode
        except subprocess.TimeoutExpired:
            rc = "timeout"
        if rc:
            failed.append(f"{case} ({rc})")
    print(f"embed_panda on {arch}: " + (f"FAIL {', '.join(failed)}" if failed else "PASS"))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
