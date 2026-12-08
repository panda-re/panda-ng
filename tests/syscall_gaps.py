"""System calls that syscalls2 does not report: forms the engine has no pairing site for, and calls
that never trap (the vDSO, the vsyscall page). Each case runs between the guest kernel's ftrace
(raw_syscalls:sys_enter, the reference) and syscalls2's on_all_sys_enter2, and checks that
syscalls2 reports what the kernel ran. A known gap is listed in GAPS: it prints GAP while it
fails, and XPASS (a failure of the run) once it passes.

Run: panda-python tests/syscall_gaps.py <images>/busybox-<arch>.json
(a tests/testmachine.py machine; on mipsel the machine's CPU is an M14Kc, which has microMIPS).

Cases (tests/programs/abigaps_<form>.S):
- arm, and aarch64 for a 32-bit task: Thumb code with SVC inside IT blocks (taken and not taken):
  syscalls2's calls from the program are the kernel's, in order.
- arm: the old ABI, "swi 0x900014" (the number in the immediate) with r7 = 64. A kernel with
  OABI_COMPAT runs getpid (20); the engine reads r7. Without OABI_COMPAT the kernel reads r7 too,
  and the case has nothing to compare (it says so, and makes no check).
- mipsel: SYSCALL in microMIPS code: syscalls2's calls from the program are the kernel's.
- x86_64: the legacy vsyscall page's gettimeofday and time, 32 calls the kernel emulates without
  a system call instruction: syscalls2 reports them, or tells its consumers it cannot.
- x86_64, aarch64: date in a loop (busybox's date reads the clock through the vDSO when the
  clocksource allows it) under the boot clocksource, then under a fallback clocksource, under which the
  vDSO falls back to the system call (jiffies is not selectable at run time on these kernels: x86_64
  then takes acpi_pm or hpet, which the vDSO does not read; aarch64 has no other): under it syscalls2 reports each clock_gettime the
  kernel ran (and at least one per date); under the boot clocksource, if the kernel ran fewer
  clock_gettime calls than dates (the vDSO answered), syscalls2 reports them or discloses that it
  cannot.
"""
import argparse
import base64
import importlib
import json
import os
import re
import sys
import tempfile
from collections import Counter

from testlib import Checks, in_program, progress
from testmachine import Agent, Machine

PANDA_TEST = dict(area="syscalls", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "arm", "mipsel"], plugins=["syscalls2"], timeout=1200)

ap = argparse.ArgumentParser()
ap.add_argument("image")
opt = ap.parse_args()

GAPS = {
    "OABI swi: syscalls2's numbers are the kernel's":
        "the engine reads the number from r7 and ignores the SVC immediate",
    "microMIPS SYSCALL: syscalls2's calls are the kernel's":
        "the microMIPS SYSCALL is not a pairing site: microMIPS programs report no calls",
    "vsyscall page: syscalls2 reports its calls or discloses that it cannot":
        "the vsyscall page's calls are emulated without a trap, and nothing tells consumers",
    "vDSO clock_gettime: syscalls2 reports it or discloses that it cannot":
        "vDSO calls never trap, and nothing tells consumers",
}
T = "/sys/kernel/tracing"
CS = "/sys/devices/system/clocksource/clocksource0"
CLOCK_GETTIME = {"x86_64": 228, "aarch64": 113}
FALLBACK = ("acpi_pm", "hpet")
EXECVE = {"x86_64": 59, "aarch64": 221, "arm": 11, "mipsel": 4011}
DATES = 40
LINE = re.compile(r"^\s*(.*)-(\d+)\s+\[(\d+)\]\s+\S+\s+(\d+\.\d+): sys_enter: NR (-?\d+) ")

image = opt.image
with open(image) as f:
    img = json.load(f)
if img["arch"] == "mipsel":
    # microMIPS needs a CPU that has it: the malta machine with an M14Kc
    img["extra_args"] = list(img["extra_args"]) + ["-cpu", "M14Kc"]
    image = os.path.join(tempfile.mkdtemp(prefix="syscall_gaps-"), "busybox-mipsel-m14kc.json")
    with open(image, "w") as f:
        json.dump(img, f)
machine = Machine(image)
arch = machine.arch
C = Checks(arch, GAPS)
panda = machine.panda()
agent = Agent(panda)


def program(form):
    return base64.b64decode(importlib.import_module("abigaps_programs").PROGRAMS[form])


class Sc2:
    def __init__(self):
        panda.load_plugin("syscalls2")
        self.on = False
        self.events = []

        @panda.ppp("syscalls2", "on_all_sys_enter2", name="gaps_enter")
        def enter(cpu, pc, call, ctx):
            if self.on:
                self.events.append((ctx.no, in_program(pc)))


sc2 = Sc2()


def run(cmd):
    """(rc, the kernel's enters [(comm, nr)], syscalls2's enters [(nr, in the program)], output)"""
    agent.run(f"echo > {T}/trace")
    sc2.events = []
    sc2.on = True
    _, out = agent.run(f"echo 1 > {T}/tracing_on; {cmd}; rc=$?; echo 0 > {T}/tracing_on; echo rc=$rc")
    sc2.on = False
    out = out.decode(errors="replace")
    agent.run(f"cat {T}/trace > /tmp/trace")
    kernel = [(m[1].strip(), int(m[5])) for m in map(LINE.match, agent.get("/tmp/trace").decode(
        errors="replace").splitlines()) if m]
    return out.rsplit("rc=", 1)[-1].strip(), kernel, list(sc2.events), out


R = {}


def case_program(name, form):
    agent.put("/tmp/abigaps", program(form))
    rc, kernel, trap, out = run("/tmp/abigaps")
    # ftrace names a task by its last comm: the shell's child before its execve is "abigaps" too
    k = [nr for comm, nr in kernel if comm == "abigaps"]
    k = k[max((i + 1 for i, nr in enumerate(k) if nr == EXECVE[arch]), default=0):]
    t = [nr for nr, inprog in trap if inprog]
    R[name] = dict(rc=rc, kernel=k, syscalls2=t)
    progress(f"{name}: rc {rc}; kernel {Counter(k)}; syscalls2 {Counter(t)}")


def case_clock(name):
    cmd = f"for i in $(seq {DATES}); do date +%s > /dev/null; done"
    nr = CLOCK_GETTIME[arch]
    out = {}
    for cs in ("boot", "jiffies"):
        if cs == "jiffies":
            # jiffies where the kernel takes it at run time; else a clocksource the vDSO does not
            # read (x86: hpet, acpi_pm), which falls back to the system call the same way
            for c in ["jiffies"] + [c for c in R["clocksources"].split() if c in FALLBACK]:
                agent.run(f"echo {c} > {CS}/current_clocksource")
                if agent.run(f"cat {CS}/current_clocksource")[1].decode().strip() == c:
                    break
        clock = agent.run(f"cat {CS}/current_clocksource")[1].decode().strip()
        rc, kernel, trap, _ = run(cmd)
        out[cs] = dict(clocksource=clock, rc=rc, kernel=sum(1 for c, n in kernel if c == "date" and n == nr),
                       kernel_all=sum(1 for c, n in kernel if n == nr), syscalls2=sum(1 for n, _ in trap if n == nr))
        progress(f"{name} ({clock}): {out[cs]}")
    R[name] = out


@panda.queue_blocking
def drive():
    machine.revert(panda, agent)
    agent.run(f"echo 0 > {T}/tracing_on; echo 4096 > {T}/buffer_size_kb; "
              f"echo 1 > {T}/events/raw_syscalls/enable")
    R["clocksources"] = agent.run(f"cat {CS}/available_clocksource")[1].decode().strip()
    if arch in ("arm", "aarch64"):
        case_program("thumb", "thumb")
    if arch == "arm":
        case_program("oabi", "oabi")
    if arch == "mipsel":
        R["cpu"] = agent.run("grep -m1 'cpu model' /proc/cpuinfo; grep -m1 ASEs /proc/cpuinfo")[1].decode()
        case_program("micromips", "micromips")
    if arch == "x86_64":
        case_program("vsyscall", "x86_64")
    if arch in CLOCK_GETTIME:
        case_clock("vdso")
    panda.end_analysis()


panda.run()
print("available clocksources:", R.get("clocksources"), R.get("cpu", ""))

if "thumb" in R:
    r = R["thumb"]
    C.check("Thumb SVC in IT blocks: the program exited 0", r["rc"] == "0", r["rc"])
    C.check("Thumb SVC in IT blocks: syscalls2's calls are the kernel's",
            r["kernel"] and r["syscalls2"] == r["kernel"],
            dict(kernel=Counter(r["kernel"]), syscalls2=Counter(r["syscalls2"])))
if "oabi" in R:
    r = R["oabi"]
    C.check("OABI swi: the program exited 0", r["rc"] == "0", r["rc"])
    if 20 not in r["kernel"]:
        print("OABI swi: the kernel ran r7's number (no OABI_COMPAT): nothing to compare;"
              f" kernel {Counter(r['kernel'])}, syscalls2 {Counter(r['syscalls2'])}")
    else:
        C.check("OABI swi: syscalls2's numbers are the kernel's", r["syscalls2"] == r["kernel"],
                dict(kernel=Counter(r["kernel"]), syscalls2=Counter(r["syscalls2"])))
if "micromips" in R:
    r = R["micromips"]
    C.check("microMIPS SYSCALL: the program exited 0", r["rc"] == "0", r["rc"])
    C.check("microMIPS SYSCALL: syscalls2's calls are the kernel's",
            r["kernel"] and r["syscalls2"] == r["kernel"],
            dict(kernel=Counter(r["kernel"]), syscalls2=Counter(r["syscalls2"])))
if "vsyscall" in R:
    r = R["vsyscall"]
    if r["rc"] != "0":
        print(f"vsyscall page: the program exited {r['rc']} (a kernel with vsyscall=none faults):"
              " nothing to check")
    else:
        C.check("vsyscall page: syscalls2 reports its calls or discloses that it cannot",
                sum(1 for n in r["syscalls2"] if n in (96, 201)) >= 32,
                dict(kernel=Counter(r["kernel"]), syscalls2=Counter(r["syscalls2"])))
if "vdso" in R:
    b, j = R["vdso"]["boot"], R["vdso"]["jiffies"]
    if j["clocksource"] == b["clocksource"]:
        print(f"fallback clocksource: the kernel kept {j['clocksource']} (no other is selectable"
              " at run time): the fallback is not checked")
    else:
        C.check("fallback clocksource: the dates ran", j["rc"] == "0", j)
        C.check("fallback clocksource: each date's clock_gettime is a system call syscalls2 reports",
                j["kernel"] >= DATES and j["syscalls2"] >= j["kernel_all"], j)
    if b["kernel"] >= DATES:
        print(f"vDSO clock_gettime: under {b['clocksource']} the vDSO falls back to the system call:"
              " nothing to check")
    else:
        C.check("vDSO clock_gettime: syscalls2 reports it or discloses that it cannot",
                b["syscalls2"] >= DATES, b)
sys.exit(C.report(f"SYSCALL_GAPS arch={arch}"))
