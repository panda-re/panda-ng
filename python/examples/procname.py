#!/usr/bin/env python3
'''
procname.py: count the blocks one program runs, with a procname= callback filter.

Run: panda-python python/examples/procname.py <dir>/debian-13-x86_64.json

The argument is an image description written by pandare2.mkimage (tests/README.md says how to
build images), with the guest kernel's ISF (its `isf`): the procname= callback needs osi_isf,
and pandare2 loads it (and osi) with that ISF. Run it on a copy of the image:
reverting and running the guest writes to it.

A queued function reverts the guest to its root snapshot, runs `md5sum /etc/passwd` on the serial
console and ends the run. The before_block_exec callback is registered with procname="md5sum": it
runs only on a vCPU whose current process is md5sum (the engine's process filter, from osi_isf).
'''
from sys import argv
from pandare2 import Panda

panda = Panda(generic=argv[1])     # procname= below: pandare2 loads osi and osi_isf (the image's ISF)
blocks = {"user": 0, "kernel": 0}

@panda.queue_blocking
def run_cmd():
    panda.revert_sync("root")
    print(panda.run_serial_cmd("md5sum /etc/passwd"))
    panda.end_analysis()

@panda.cb_before_block_exec(procname="md5sum")
def md5sum_blocks(cpu, tb):
    blocks["kernel" if panda.in_kernel_mode(cpu) else "user"] += 1

panda.run()
print(f"md5sum ran {blocks['user']} user-mode and {blocks['kernel']} kernel-mode blocks")
