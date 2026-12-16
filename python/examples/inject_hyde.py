#!/usr/bin/env python3
'''
inject_hyde.py: make a running program run system calls for the host, HyDE style.

Run: panda-python python/examples/inject_hyde.py <dir>/debian-13-x86_64.json

The argument is an image description written by pandare2.mkimage (tests/README.md says how to
build images); any Linux guest with a shell on its serial console works. Run it on a copy of the
image: reverting and running the guest writes to it.

The guest runs `sleep 3`. `panda.inject.coopt` borrows the task whose nanosleep (or
clock_nanosleep) asks for 3 seconds: when the sleep is back in user mode from it, it runs a
sequence of system calls: getpid, openat and read of /etc/hostname (the path and the buffer are
In and Out arguments, copied through a scratch area the session maps), write() of what it read to
its own stdout, close. The host gets every value back in the generator. Then the sleep's
registers go back and it exits normally; its output shows the bytes the injected write() wrote.

Each `yield syscall(...)` is one system call the task makes: the generator gets its value (a
negative errno on failure). In, Out, `ctx.alloc`, `ctx.write` and `ctx.read` use the task's own
memory with its own permissions. The borrowing (coopt) is HyDE's idea (Fasano et al., ACSAC '24).
'''
from sys import argv
from pandare2 import Panda
from pandare2.inject import syscall, In, Out

panda = Panda(generic=argv[1])
SECONDS = 3
results = {}


def hyde(ctx):
    '''What the sleep does for us after its nanosleep'''
    results["pid"] = yield syscall("getpid")
    fd = yield syscall("openat", -100, In("/etc/hostname"), 0, check=True)  # AT_FDCWD, O_RDONLY
    n = yield syscall("read", fd, buf := Out(200), 200)
    results["read"] = buf.data[:max(n, 0)]
    results["write"] = yield syscall("write", 1, In(results["read"]), max(n, 0))
    yield syscall("close", fd)
    return n


def sleeps_3s(cpu, callno):
    '''The timespec argument (nanosleep's first, clock_nanosleep's third) says SECONDS'''
    for i in (1, 3):
        try:
            ts = panda.arch.get_arg(cpu, i, convention="syscall")
            sec = panda.virtual_memory_read(cpu, ts, 4)
        except ValueError:
            continue
        if SECONDS in (int.from_bytes(sec, "little"), int.from_bytes(sec, "big")):
            return True
    return False


@panda.queue_blocking
def run_cmds():
    panda.revert_sync("root")
    c = panda.inject.coopt(["nanosleep", "clock_nanosleep", "clock_nanosleep_time32"], hyde,
                           predicate=sleeps_3s, timeout=10)
    print(panda.run_serial_cmd(f"sleep {SECONDS}; echo sleep exited $?"))
    print(panda.run_serial_cmd("cat /etc/hostname"))
    try:
        n = c.result(30)
        print(f"injected: pid {results.get('pid')}, read {n} bytes {results.get('read')!r}, "
              f"wrote {results.get('write')}")
    except Exception as e:
        print(f"injection failed: {e!r}")
    panda.end_analysis()


panda.run()
print("engine:", panda.inject.stats())
