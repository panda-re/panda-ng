"""The instruction count read from callbacks and hooks, wherever their instruction is in its block.

Run: panda-python tests/rr_icount.py <dir>/debian-13-x86_64.json [workdir]

Records a test program (tests/programs/calls) and replays it. In both, block, instruction and memory
callbacks and an address hook on an instruction in the middle of a block read
Panda.rr_get_guest_instr_count(). Most of these run where QEMU itself can't read the count ("Bad
icount read" used to end the process). The count must be the number of instructions completed before
the callback's own: one more at each next instruction of straight-line code, the same in every
callback of one instruction, and the same in the recording and the replay.
"""
import json
import os
import subprocess
import sys
import tempfile

from pandare2 import Panda
from testlib import MAGIC, hypercall_args, in_program, upload

PANDA_TEST = dict(area="rr", tier="guest", fixture="cloud-debian-13",
                  arches=["x86_64", "aarch64", "riscv64"], args=["{fixture}", "{work}"])


def child(mode, image, name, out):
    panda = Panda(generic=image, capabilities=["record"] if mode == "record" else None)
    events, hooked = [], []
    rr_on = panda.libpanda.rr_on

    def note(kind, pc):
        if rr_on():
            events.append((kind, pc, panda.rr_get_guest_instr_count()))

    @panda.cb_start_block_exec(name="block", enabled=False, observe_only=True)
    def block(cpu, tb):
        pc = panda.arch.get_pc(cpu)
        if in_program(pc):
            note("block", pc)

    @panda.cb_insn_translate(name="translate", enabled=False, observe_only=True)
    def translate(cpu, pc):
        return in_program(pc)

    @panda.cb_insn_exec(name="insn", enabled=False, observe_only=True)
    def insn(cpu, pc):
        if in_program(pc):
            note("insn", pc)
        return 0

    @panda.cb_virt_mem_after_read(name="read", enabled=False, observe_only=True)
    def read(cpu, pc, addr, size, buf):
        if in_program(pc):
            note("mem", pc)

    @panda.cb_virt_mem_after_write(name="write", enabled=False, observe_only=True)
    def write(cpu, pc, addr, size, buf):
        if in_program(pc):
            note("mem", pc)

    @panda.hypercall(MAGIC, observe_only=True)
    def window(cpu):        # the program's own: 1 as it begins, 2 as it ends
        if rr_on():
            for n in ("block", "translate", "insn", "read", "write"):
                (panda.enable_callback if hypercall_args(panda, cpu)[0] == 1 else panda.disable_callback)(n)

    if mode == "record":
        @panda.queue_blocking
        def drive():
            panda.revert_sync("root")
            upload(panda, "calls", panda.arch_name)
            panda.run_serial_cmd("true")
            panda.record(name)
            panda.wait_rr("record")
            panda.run_serial_cmd("/tmp/calls; echo rc=$?", timeout=600)
            panda.end_record()
            panda.wait_rr("off")
            panda.end_analysis()
        panda.run()
    else:
        for pc in json.load(open(name + ".hooks")):
            @panda.hook(pc, kernel=False, observe_only=True)
            def hook(cpu, tb, h, pc=pc):
                hooked.append((pc, panda.rr_get_guest_instr_count()))
        panda.run_replay(name)
    with open(out, "w") as f:
        json.dump({"events": events, "hooked": hooked}, f)


def main():
    image = sys.argv[1]
    work = sys.argv[2] if len(sys.argv) > 2 else tempfile.mkdtemp(prefix="rricount-")
    name = os.path.join(work, "calls")
    r = {}
    for mode in ["record", "replay"]:
        out = os.path.join(work, mode + ".json")
        rc = subprocess.run([sys.executable, "-u", __file__, "--child", mode, image, name, out], timeout=900).returncode
        r[mode] = json.load(open(out)) if rc == 0 else {"events": [], "hooked": []}
        print(f"{mode}: rc={rc}, {len(r[mode]['events'])} reads")
        if mode == "record":
            # hook instructions that never start a block
            blocks = {pc for k, pc, _ in r[mode]["events"] if k == "block"}
            pcs = sorted({pc for k, pc, _ in r[mode]["events"] if k == "insn"} - blocks)
            json.dump(pcs[:3] + pcs[-3:], open(name + ".hooks", "w"))
    ev = r["replay"]["events"]
    insns = [(pc, n) for k, pc, n in ev if k == "insn"]
    steps = [b[1] - a[1] for a, b in zip(insns, insns[1:])]
    at = {n: pc for pc, n in insns}
    checks = {
        "callbacks read the count in the recording and the replay": len(insns) > 100,
        "each instruction has a count of its own, in order": all(s >= 1 for s in steps),
        "one more at each next instruction, but where the kernel ran": steps.count(1) > 0.9 * len(steps),
        "memory callbacks have their instruction's count":
            any(k == "mem" for k, _, _ in ev) and all(at.get(n) == pc for k, pc, n in ev if k == "mem"),
        "block callbacks have their first instruction's count":
            any(k == "block" for k, _, _ in ev) and all(at.get(n) == pc for k, pc, n in ev if k == "block"),
        "address hooks in the middle of a block have their instruction's count":
            bool(r["replay"]["hooked"]) and all(at.get(n) == pc for pc, n in r["replay"]["hooked"]),
        # but for blocks: the two don't divide the code into blocks at the same places
        "the recording and the replay read the same counts":
            [e for e in r["record"]["events"] if e[0] != "block"] == [e for e in ev if e[0] != "block"],
    }
    for k, ok in checks.items():
        print(f"  {'PASS' if ok else 'FAIL'} {k}")
    sys.exit(0 if all(checks.values()) else 1)


if __name__ == "__main__":
    if sys.argv[1] == "--child":
        child(*sys.argv[2:6])
    else:
        main()
