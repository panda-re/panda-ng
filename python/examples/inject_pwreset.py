#!/usr/bin/env python3
'''
inject_pwreset.py: reset root's password in a running guest, with system calls a borrowed task
makes.

Based on HyDE (MIT), Fasano et al., ACSAC '24: its PwReset program (hyde_programs/pwreset.cpp).

Run: panda-python python/examples/inject_pwreset.py <dir>/debian-13-x86_64.json [shadow file]

The argument is an image description written by pandare2.mkimage (tests/README.md says how to
build images); any Linux guest with a shell on its serial console works. Run it on a copy of the
image: reverting and running the guest writes to it, and this changes its password file.

`panda.inject.coopt(None, pw_reset(path, HASH))` borrows the next task that makes a system call.
It checks it is root (geteuid; otherwise Decline borrows another), reads the shadow file with
ctx.read_file, puts HASH in root's line and writes the file back with ctx.write_file. HASH is
`openssl passwd -6 -salt hydeport newpassword`: the guest only stores it.
'''
from sys import argv

from pandare2.inject import syscall, Decline

HASH = ("$6$hydeport$JykalHSlqSYCvEqGAGkreiBxzy8UrFgZB86wXrruHmD5zTcf8JTgyyCXiwTu0x6toYHwU0"
        "SilSqDdSNMofw9P/")


def pw_reset(path, new_hash):
    '''A generator function: root's hash in @path becomes @new_hash; returns the old one (None if
    the file has no root line)'''
    def gen(ctx):
        if (yield syscall("geteuid")) != 0:
            raise Decline()
        lines = (yield from ctx.read_file(path)).decode().split("\n")
        old = None
        for i, line in enumerate(lines):
            f = line.split(":")
            if f[0] == "root" and len(f) > 1:
                old, f[1] = f[1], new_hash
                lines[i] = ":".join(f)
        if old is not None:
            yield from ctx.write_file(path, "\n".join(lines), create=False)
        return old
    return gen


if __name__ == "__main__":
    from pandare2 import Panda

    path = argv[2] if len(argv) > 2 else "/etc/shadow"
    panda = Panda(generic=argv[1])

    @panda.queue_blocking
    def run():
        panda.revert_sync("root")
        print("before:", panda.run_serial_cmd(f"grep ^root: {path}"))
        c = panda.inject.coopt(None, pw_reset(path, HASH), timeout=30)
        panda.run_serial_cmd("true")
        print("old hash:", c.result(60))
        print("after: ", panda.run_serial_cmd(f"grep ^root: {path}"))
        panda.end_analysis()

    panda.run()
