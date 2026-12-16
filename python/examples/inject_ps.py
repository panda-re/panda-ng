#!/usr/bin/env python3
'''
inject_ps.py: list the guest's processes from inside it, with system calls a borrowed task makes.

Based on HyDE (MIT), Fasano et al., ACSAC '24: its HyperPS program (hyde_programs/ps.cpp).

Run: panda-python python/examples/inject_ps.py <dir>/debian-13-x86_64.json

The argument is an image description written by pandare2.mkimage (tests/README.md says how to
build images); any Linux guest with a shell on its serial console works. Run it on a copy of the
image: reverting and running the guest writes to it.

`panda.inject.coopt(None, hyper_ps)` borrows the next task that makes any system call. Once that
call is back, the task runs hyper_ps's calls: geteuid (a task that isn't root raises Decline and
the next one is borrowed), then openat/getdents64/close of /proc, and, for each process, its
/proc/<pid>/cmdline and comm through ctx.read_file. Then the task's registers go back and it goes
on with what it was doing.
'''
import struct
from sys import argv

from pandare2.inject import syscall, In, Out, Decline, InjectFailed, AT_FDCWD, O_RDONLY


def hyper_ps(ctx):
    '''{pid: (command line, comm)} of every process, read by the borrowed task'''
    if (yield syscall("geteuid")) != 0:
        raise Decline()                     # not root: give this task back, borrow another
    fd = yield syscall("openat", AT_FDCWD, In("/proc"), O_RDONLY, check=True)
    order = "<" if ctx.panda.endianness == "little" else ">"
    pids = []
    while True:
        n = yield syscall("getdents64", fd, d := Out(4096), 4096)
        if n <= 0:
            break
        pos = 0
        while pos < n:                      # struct linux_dirent64
            _ino, _off, reclen, dtype = struct.unpack_from(order + "QqHB", d.data, pos)
            name = d.data[pos + 19:pos + reclen].split(b"\0", 1)[0]
            if dtype == 4 and name.isdigit():       # DT_DIR
                pids.append(int(name))
            pos += reclen
    yield syscall("close", fd)
    procs = {}
    for pid in pids:
        try:
            cmd = yield from ctx.read_file(f"/proc/{pid}/cmdline")
            comm = yield from ctx.read_file(f"/proc/{pid}/comm")
        except InjectFailed:                # it exited meanwhile
            continue
        procs[pid] = (cmd.replace(b"\0", b" ").strip().decode(errors="replace"),
                      comm.strip().decode(errors="replace"))
    return procs


if __name__ == "__main__":
    from pandare2 import Panda

    panda = Panda(generic=argv[1])

    @panda.queue_blocking
    def run():
        panda.revert_sync("root")
        c = panda.inject.coopt(None, hyper_ps, timeout=30)
        panda.run_serial_cmd("ls /proc > /dev/null")      # a few root tasks making calls
        procs = c.result(60)
        print(f"{'PID':>6}  {'COMM':16} COMMAND   (borrowed after {c.tries} tries)")
        for pid, (cmd, comm) in sorted(procs.items()):
            print(f"{pid:>6}  {comm:16} {cmd}")
        panda.end_analysis()

    panda.run()
