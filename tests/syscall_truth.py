"""The guest kernel as the reference: every system call the kernel's ftrace records, syscalls2
reports, with the same number, arguments and return, on the same vCPU and in the same order.

Run: panda-python tests/syscall_truth.py <images>/busybox-<arch>.json [--smp N] [--intel]
(tests/mkbusybox.py images: x86_64, aarch64, armel, riscv32, riscv64, mipsel, mipseb, mips64el, mips64eb,
powerpc, powerpc64, powerpc64le, loongarch64; an i386 one is a 32-bit Debian kernel with busybox, made the same
way). It runs on a tests/testmachine.py machine (built and snapshotted the first time, 4-10 s) with
N vCPUs (default 1; MIPS machines boot one CPU without an MT SMP kernel); --intel makes the x86
CPU GenuineIntel, whose 32-bit vDSO on x86_64 enters through sysenter (the default, qemu64, is AMD:
syscall). Programs go in and the kernel's trace comes out through the agent. 10-40 s per arch once
the machine exists. On aarch64 the arm builds of the programs also run, as 32-bit tasks; on x86_64
and i386, a 32-bit program through int 0x80 and the vDSO.

On these guests (Linux) syscalls2's returns come from the engine's pairing (panda/syscall-pair.h),
keyed by task (x86_64: the per-CPU kernel stack word; i386: TSS.sp1; aarch64: SP_EL1; arm: SP_svc;
riscv64 and riscv32: sscratch; MIPS: kernelsp[cpu]; ppc: SPRG3; ppc64: the PACA's kstack; loongarch64: the
per-CPU kernelsp at KS3's offset); on x86_64 its
x86_64 ABI and the i386 ABIs (int 0x80, and a 32-bit task's vDSO
entries: sysenter, and syscall from compat mode). on_all_sys_enter2 and on_all_sys_return2
record every call, with the call's id from syscalls2_current_call() (the same at its entry and its
return) and the arguments where the kernel reads them at the entry: the ABI's registers, and for
a vDSO entry argument 2 from ebp (syscall) and argument 6 from the user stack, where
__kernel_vsyscall pushed ebp; MIPS o32 arguments 5 and 6 from the user stack (unknown, and not
compared, when the page is not in the TLB, through which alone the host reaches it). A return's
value is the kernel's: MIPS and PowerPC sc report an error with a flag ($a3, CR0.SO) and the
positive error number, which the test negates.
SC2_ARGS="task_key=false" loads syscalls2 with the call key instead. SC2_MODE selects how the
calls are recorded: "context" (the default) with on_all_sys_enter2 and on_all_sys_return2; "all"
(or SC2_ON_ALL=1)
with on_all_sys_enter and on_all_sys_return (no syscall_ctx_t: the ABI from the trap, its
instruction, the task's mode, the number's range; the same checks but syscalls2's own decoding of
mmap2's argument 6, which needs the context); "typed" as "all", and the calls' own typed
callbacks (on_sys_read_enter, ...) of a handful of calls (TYPED) as well: each of those calls the
kernel makes gets exactly one of its own enter callbacks, with the kernel's arguments as the
callback's types give them, and one return callback with the same arguments when it returns; no
other call gets one. SC2_SETS_LOG=n gives the
engine 2^n sets of 4 pending calls (PANDA_SYSCALL_PAIR_SETS_LOG; 0: one set, so that the
workloads' blocked calls fill it): the oldest calls are evicted, so a call may have no return,
but a return delivered must still be its call's, and there must be no more calls without a
return than calls evicted or not kept (a full set whose other calls are all being delivered).

The "blocking" workload has many tasks blocked in reads and nanosleeps at once and moves them to
other vCPUs while they are blocked: with --smp 4 their calls return on other vCPUs than they
entered.

--set races runs tests/syscall_races.py's workloads instead (RACES; that file's docstring), with
these checks and a few more of its own.

For each workload the guest's ftrace records raw_syscalls:sys_enter and sys_exit (pid, number,
arguments, return) and syscalls2 every call, both around the workload. The tracing window is
inside syscalls2's, so on each vCPU the kernel's enters are a contiguous run of syscalls2's: its
enter comes at the trap and the kernel's tracepoint follows it on the same vCPU before anything
can preempt the task. Checks, per workload:
- the enters: on every vCPU, the kernel's enters are syscalls2's, in order, with the same number
  and arguments (i386 and arm: 32 bits); the first ten differences are printed with their context;
- the i386 program's calls through the vDSO: syscalls2 reports them (under its i386 profile),
  mmap2's argument 6 as syscalls2 decodes it is the kernel's, and signals interrupted some (a
  restart runs the vDSO's int $0x80: a new call);
- each call the kernel restarted (it ended with -ERESTART* and syscalls2 reported no return)
  is one of the engine's restarts (counted over the workload), so none was left pending;
- the returns, per call (the kernel's enter gives syscalls2's call id; the kernel's exit is that
  task's next event): exactly one return, with the kernel's value; except
  - a call the kernel ends with -ERESTART*: none (the task traps again: a new call), or one with
    -EINTR (the signal code's value, which the task sees);
  - no return: exit and exit_group (the kernel records no exit either), execve and execveat that
    succeed, and rt_sigreturn/sigreturn (they return to the interrupted code, not past the call);
    and the calls syscalls2's tables mark panda_noreturn (execve on arm and i386, execveat), even
    when they fail;
  - a task's last call in the window may have no exit recorded, or an exit and no return (the
    task died on its way to user mode, as a thread does in a group exit): not checked;
- nothing was lost (ftrace's overrun counters).
A child's first event is the exit of its parent's clone (ret 0) with no enter. syscalls2 reports
it for a child in its caller's address space (vfork, threads) as a return of the caller's call,
flagged CHILD: these are not the caller's return, and are left out. Checks are split by ABI,
int 0x80 from a 64-bit task, the i386 vDSO entries (whose returns land past the vDSO's int $0x80,
not after the entry instruction), vfork and clone3 (whose flags are in memory).
"""
import argparse
import base64
import importlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import defaultdict, namedtuple

from testlib import Checks, progress
from testmachine import AGENT_ARCH, Agent, Machine, agent_key

PANDA_TEST = dict(area="syscalls", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "arm", "i386", "riscv32", "riscv64", "mipsel", "mips",
                          "mips64el", "mips64", "ppc", "ppc64", "ppc64le", "loongarch64"],
                  plugins=["syscalls2"], variants=dict(smp=[1, 4], intel=[False, True]), timeout=1800)

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--smp", type=int, default=1)
ap.add_argument("--intel", action="store_true")
# tests/syscall_races.py runs this file with --set races: its workloads and checks (RACES)
ap.add_argument("--set", choices=["truth", "races"], default="truth")
opt = ap.parse_args()
RACE = opt.set == "races"

ABI_X86_64, ABI_I386, ABI_AARCH64, ABI_ARM, ABI_RISCV64, ABI_O32, ABI_N64, ABI_PPC32, ABI_PPC64, \
    ABI_N32, ABI_LOONGARCH64, ABI_RISCV32 = range(12)
ENTER, RETURN = 1, 2
M64, M32 = (1 << 64) - 1, (1 << 32) - 1
T = "/sys/kernel/tracing"
RESTART = {-512, -513, -514, -516}      # ERESTARTSYS, ERESTARTNOINTR, ERESTARTNOHAND, ERESTART_RESTARTBLOCK
EINTR = 4
# Older MIPS kernels' regs_return_value ignores $a3, so their raw_syscalls:sys_exit gives an error
# as the positive number. Such a kernel (no exit in [-EMAXERRNO, -1], positive ERESTART* exits):
# its exits are taken as either sign, and a positive ERESTART* as a restart.
MIPS_POSITIVE_ERRORS = [None]
# Per ABI: calls the kernel never ends (no exit event), calls that don't return past the call
# (rt_sigreturn), calls that don't return when they succeed (execve), vfork, and clone.
NO_EXIT = {ABI_X86_64: {60, 231}, ABI_I386: {1, 252}, ABI_AARCH64: {93, 94}, ABI_ARM: {1, 248},
           ABI_RISCV64: {93, 94}, ABI_O32: {4001, 4246}, ABI_N64: {5058, 5205},
           ABI_PPC32: {1, 234}, ABI_PPC64: {1, 234}, ABI_N32: {6058, 6205}, ABI_LOONGARCH64: {93, 94},
           ABI_RISCV32: {93, 94}}
SIGRETURN = {ABI_X86_64: {15}, ABI_I386: {119, 173}, ABI_AARCH64: {139}, ABI_ARM: {119, 173},
             ABI_RISCV64: {139}, ABI_O32: {4119, 4193}, ABI_N64: {5211}, ABI_PPC32: {119, 172},
             ABI_PPC64: {119, 172}, ABI_N32: {6211}, ABI_LOONGARCH64: {139}, ABI_RISCV32: {139}}
EXECVE = {ABI_X86_64: {59, 322}, ABI_I386: {11, 358}, ABI_AARCH64: {221, 281}, ABI_ARM: {11, 387},
          ABI_RISCV64: {221, 281}, ABI_O32: {4011, 4356}, ABI_N64: {5057, 5316},
          ABI_PPC32: {11, 362}, ABI_PPC64: {11, 362}, ABI_N32: {6057, 6320},
          ABI_LOONGARCH64: {221, 281}, ABI_RISCV32: {221, 281}}
# Calls syscalls2's tables mark panda_noreturn: it reports no return for them, even a failed one
SC2_NORETURN = {ABI_X86_64: {322}, ABI_I386: {11, 358}, ABI_AARCH64: set(), ABI_ARM: {11, 387},
                ABI_RISCV64: set(), ABI_O32: {4356}, ABI_N64: set(), ABI_PPC32: set(),
                ABI_PPC64: set(), ABI_N32: set(), ABI_LOONGARCH64: set(), ABI_RISCV32: set()}
VFORK = {ABI_X86_64: {58}, ABI_I386: {190}, ABI_AARCH64: set(), ABI_ARM: {190}, ABI_RISCV64: set(),
         ABI_O32: set(), ABI_N64: set(), ABI_PPC32: {189}, ABI_PPC64: {189}, ABI_N32: set(),
         ABI_LOONGARCH64: set(), ABI_RISCV32: set()}
CLONE = {ABI_X86_64: 56, ABI_I386: 120, ABI_AARCH64: 220, ABI_ARM: 120, ABI_RISCV64: 220,
         ABI_O32: 4120, ABI_N64: 5055, ABI_PPC32: 120, ABI_PPC64: 120, ABI_N32: 6055,
         ABI_LOONGARCH64: 220, ABI_RISCV32: 220}
CLONE3 = 435
CLONE_VFORK = 0x4000
ABI_GROUP = {ABI_X86_64: "x86_64 ABI", ABI_I386: "i386 ABI", ABI_AARCH64: "aarch64 ABI",
             ABI_ARM: "arm ABI", ABI_RISCV64: "riscv64 ABI", ABI_O32: "o32 ABI", ABI_N64: "n64 ABI",
             ABI_PPC32: "ppc32 ABI", ABI_PPC64: "ppc64 ABI", ABI_N32: "n32 ABI",
             ABI_LOONGARCH64: "loongarch64 ABI", ABI_RISCV32: "riscv32 ABI"}
# syscalls2's ProfileType (syscalls2.h) of each ABI it pairs through the engine; 0, its i386
# profile for the vDSO's entries
PROFILE_ABI = {12: ABI_X86_64, 1: ABI_I386, 0: ABI_I386, 3: ABI_AARCH64, 2: ABI_ARM,
               14: ABI_RISCV64, 4: ABI_O32, 6: ABI_N64, 15: ABI_PPC32, 16: ABI_PPC64, 5: ABI_N32,
               17: ABI_LOONGARCH64, 18: ABI_RISCV32}
PROFILE_VDSO = 0
MMAP2 = 192
CHILD = 1 << 4                          # PANDA_SYSCALL_CHILD

# Workloads: name, the guest programs it needs ((name, build), put at /tmp/<name>), the shell
# command run inside the window. Each exits 0 but threads (3: its side thread's exit_group).
SHELL = [
    ("pipelines", [], "ls -la /bin | sort -k5 -n | tail -3 | md5sum; "
                      "find /proc/self/ -maxdepth 1 | xargs ls -ld | wc -l; grep -c processor /proc/cpuinfo"),
    ("fork/exec", [], "for i in $(seq 50); do /bin/true; sh -c 'echo x > /dev/null'; done"),
    # Many tasks blocked in calls at once, moved to other vCPUs while they are blocked: readers
    # block in read on a pipe for each line their writer echoes (busybox's read takes a byte at
    # a time), writers in nanosleep, and a loop keeps changing every shell's CPU affinity, so
    # that a blocked call returns on another vCPU than it entered (at --smp 4).
    ("blocking", [], "for j in $(seq 8); do (for i in $(seq 30); do echo $i; usleep 1000; done | "
                     "while read x; do :; done) & done; n=$(nproc); for k in $(seq 30); do "
                     "for p in $(pidof sh); do taskset -p $((1 << (k % n))) $p > /dev/null 2>&1; "
                     "done; usleep 500; done; wait"),
]
# The other arches: the programs built for the machine's agent arch (testmachine.agent_key)
OTHER = lambda b: [("return paths", [("scpaths", b)], "/tmp/scpaths")] + SHELL + [
    ("threads", [("scwork", b)], "/tmp/scwork threads"),
    ("signals", [("scwork", b)], "/tmp/scwork signals"),
]
WORKLOADS = {
    "x86_64": [
        ("x86_64 program", [("sctruth", "x86_64")], "/tmp/sctruth"),
        ("i386 program", [("sctruth", "i386")], "/tmp/sctruth"),
        ("return paths", [("scpaths", "x86_64")], "/tmp/scpaths"),
    ] + SHELL + [
        ("threads", [("scwork", "x86_64")], "/tmp/scwork threads"),
        ("signals", [("scwork", "x86_64")], "/tmp/scwork signals"),
    ],
    "aarch64": [
        ("return paths", [("scpaths", "aarch64")], "/tmp/scpaths"),
    ] + SHELL + [
        ("threads", [("scwork", "aarch64")], "/tmp/scwork threads"),
        ("signals", [("scwork", "aarch64")], "/tmp/scwork signals"),
        # 32-bit tasks: the compat ABI
        ("arm return paths", [("scpaths", "arm")], "/tmp/scpaths"),
        ("arm threads", [("scwork", "arm")], "/tmp/scwork threads"),
        ("arm signals", [("scwork", "arm")], "/tmp/scwork signals"),
    ],
}

# tests/syscall_races.py: calls that leave a pending call behind, or return somewhere unusual
# (tests/programs/scrace.c), after return wants toggled under load; then the return paths again.
# "return paths before" is the control for "after": the children it reports.
TOGGLE = "toggled return wants"
RACES = lambda b: [
    ("return paths before", [("scpaths", b)], "/tmp/scpaths"),
    ("kill and reuse", [("scrace", b)], "/tmp/scrace kill"),
    ("siglongjmp loop", [("scrace", b)], "/tmp/scrace jmp"),
    ("execve ENOENT under signals", [("scrace", b)], "/tmp/scrace exec"),
    ("vfork parent killed", [("scrace", b)], "/tmp/scrace vfkill"),
    ("return paths after", [("scpaths", b)], "/tmp/scpaths"),
    # a storm of 1-byte reads and writes, signal-interrupted sleeps and reads, and 300 ms sleeps,
    # while the return callback is removed and added again every TOGGLE_MS (last: each toggle
    # flushes the translated code, which can starve a slow single-vCPU guest: the other workloads
    # get their results first)
    (TOGGLE, [("scwork", b)], "for i in $(seq 6); do /tmp/scwork signals & usleep 300000 & "
                              "dd if=/dev/zero of=/dev/null bs=1 count=400 2>/dev/null; done; wait"),
]
TOGGLE_MS = int(os.environ.get("SC2_TOGGLE_MS", "20"))
# Races the engine does not handle yet: not run
RACES_NOT_RUN = set()
# Per arch, workloads whose guest program fails on its own: on loongarch64 the siglongjmp loop's
# scrace dies of SIGSEGV now and then (3 of 35 runs, at 1 and 4 vCPUs, also with no plugin loaded)
RACES_NOT_RUN_ARCH = {"loongarch64": {"siglongjmp loop"}}

# The 32-bit ABIs of the 64-bit kernels (the forms the engine declares, which no other test runs):
# o32 and n32 programs on mips64 (MIPS32_O32, MIPS32_N32), 32-bit programs on big-endian ppc64
# (PPC_SC32: sc 0 from a task with MSR.SF clear), and scv 0 on ppc64 (PPC_SCV)
COMPAT = lambda tag, b: [(f"{tag} return paths", [("scpaths", b)], "/tmp/scpaths"),
                         (f"{tag} threads", [("scwork", b)], "/tmp/scwork threads"),
                         (f"{tag} signals", [("scwork", b)], "/tmp/scwork signals")]
EXTRA = {"mips64el": COMPAT("o32", "mipsel") + COMPAT("n32", "mips64el-n32"),
         "mips64": COMPAT("o32", "mips") + COMPAT("n32", "mips64-n32"),
         "ppc64": [("scv program", [("sctruth", "ppc64")], "/tmp/sctruth")] + COMPAT("ppc32", "ppc"),
         "ppc64le": [("scv program", [("sctruth", "ppc64le")], "/tmp/sctruth")]}
# Arches the engine has no system-call form for: the shell workloads still run, and their checks
# are one gap, which fails (GAP) until syscalls2 reports the kernel's calls there.
UNDECLARED = {}
# Not yet declared to the engine: GAP while they fail, XPASS (a failure) once fixed.
GAPS = {}


CLOSED = set()                                  # RACE: ids of calls the kernel ended in earlier
                                                # workloads
ENDED = 1 << 5                                  # PANDA_SYSCALL_ENDED
# The reference is ftrace's sys_enter, which the kernel records after it enables interrupts: a
# fully preemptible kernel (loongarch64's is built with CONFIG_PREEMPT) can switch tasks between a
# task's trap and its sys_enter, and the reference's order is then not the traps'. Such a kernel
# boots without preemption here, as the other test kernels are built.
NO_PREEMPT = {"loongarch64": "preempt=none"}
with open(opt.image) as f:
    IMAGE_ARCH = json.load(f)["arch"]
try:
    machine = Machine(opt.image, smp=opt.smp, intel=opt.intel, append=NO_PREEMPT.get(IMAGE_ARCH, ""))
except NotImplementedError as e:
    # no test machine agent for this arch (loongarch64 in tests/busybox.sh's set)
    print(f"syscall_truth: {e}")
    print("SYSCALL_TRUTH skipped")
    sys.exit(0)
arch = machine.arch
if arch == "i386":
    # a 32-bit kernel: int 0x80 and the vDSO's sysenter
    WORKLOADS[arch] = [("i386 program", [("sctruth", "i386")], "/tmp/sctruth")] + OTHER("i386")
elif arch in UNDECLARED:
    WORKLOADS[arch] = list(SHELL)
elif arch not in WORKLOADS and arch in AGENT_ARCH:
    WORKLOADS[arch] = OTHER(agent_key(machine.image)) + EXTRA.get(agent_key(machine.image), [])
if RACE and arch in AGENT_ARCH:
    WORKLOADS[arch] = [w for w in RACES(agent_key(machine.image))
                       if w[0] not in RACES_NOT_RUN | RACES_NOT_RUN_ARCH.get(arch, set())]
BYTE_ORDER = "big" if agent_key(machine.image) in ("mips", "mips64", "ppc", "ppc64") else "little"
C = Checks(arch, GAPS)
if arch in UNDECLARED and not os.environ.get("SYSCALL_TRUTH_CHILD"):
    # The whole run in a child (syscalls2 may refuse to load, which aborts the process): its
    # result is the arch's one gap
    try:
        p = subprocess.run([sys.executable] + sys.argv, env=dict(os.environ, SYSCALL_TRUTH_CHILD="1"),
                           capture_output=True, text=True, timeout=1500)
        out, rc = p.stdout + p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        out, rc = str(e.stdout or "") + str(e.stderr or ""), "timeout"
    print("the arch's run, in a child:", *out.splitlines()[-40:], sep="\n  ")
    C.gaps["syscalls2 reports the kernel's calls"] = UNDECLARED[arch]
    C.check("syscalls2 reports the kernel's calls", rc == 0, f"the run's rc {rc}")
    sys.exit(C.report(f"SYSCALL_TRUTH arch={arch}"))
if arch not in WORKLOADS:
    print(f"syscall_truth: no workloads for {arch}")
    sys.exit(C.report("SYSCALL_TRUTH skipped"))
if arch.startswith("mips") and "task_key=false" in os.environ.get("SC2_ARGS", ""):
    # The call key's address-space part on MIPS is the ASID, which Linux gives a process anew when
    # it flushes its TLB entries (fork does, for copy-on-write): a fork's return is lost to it.
    print("syscall_truth: the call key does not pair a MIPS fork (its ASID changes)")
    sys.exit(C.report("SYSCALL_TRUTH skipped"))
EVICT = bool(os.environ.get("SC2_SETS_LOG"))
MODE = os.environ.get("SC2_MODE") or ("all" if os.environ.get("SC2_ON_ALL") else "context")
assert MODE in ("context", "all", "typed"), MODE
# SC2_MODE=typed: the calls whose own callbacks are subscribed (those of the arch's ABIs that have
# them; none with a 64-bit argument on a 32-bit ABI, whose two words the test does not decode)
TYPED = ["sys_read", "sys_write", "sys_close", "sys_openat", "sys_wait4", "sys_rt_sigprocmask",
         "sys_getppid", "sys_lseek", "sys_llseek", "sys_nanosleep", "sys_nanosleep_time32",
         "sys_clock_nanosleep", "sys_clock_nanosleep_time32", "sys_mmap", "sys_mmap_pgoff",
         "sys_mmap2", "sys_clone", "sys_newfstatat", "sys_fstatat64"]
# Each ABI's table (plugins/syscalls2/generated-in) and its numbers' range
PROTOTYPES = {ABI_X86_64: ("x64", 0), ABI_I386: ("x86", 0), ABI_AARCH64: ("arm64", 0),
              ABI_ARM: ("arm", 0), ABI_RISCV64: ("riscv64", 0), ABI_O32: ("mips", 4000),
              ABI_N64: ("mips64", 5000), ABI_PPC32: ("ppc", 0), ABI_PPC64: ("ppc64", 0),
              ABI_LOONGARCH64: ("loongarch64", 0), ABI_RISCV32: ("riscv32", 0),
              ABI_N32: ("mips64n32", 6000)}
MISSING = [0]                           # EVICT: calls with no return
JUMPED = {}                             # RACE: calls with no return in the siglongjmp loop
# RACE: tasks each workload kills while they wait in a call (tests/programs/scrace.c)
KILLED = {"kill and reuse": 200, "vfork parent killed": 40}
if EVICT:
    os.environ["PANDA_SYSCALL_PAIR_SETS_LOG"] = os.environ["SC2_SETS_LOG"]
panda = machine.panda()
agent = Agent(panda)
SCV = 0x44000001                        # scv 0

# flags: syscalls2_current_call's (the engine's delivery flags); gen, t: the toggle generation and
# the host time at the callback (TOGGLE)
Event = namedtuple("Event", "kind abi cpu vdso id num args pc ret sc2arg6 flags gen t")


class Sc2Trace:
    """syscalls2's calls, entries and returns, while on."""

    def __init__(self):
        args = {}
        for kv in os.environ.get("SC2_ARGS", "").split(","):
            if "=" in kv:
                k, v = kv.split("=", 1)
                args[k] = v
        panda.load_plugin("syscalls2", args)
        from cffi import FFI
        ffi = FFI()
        ffi.cdef("bool syscalls2_current_call(void *cpu, uint64_t *id, uint32_t *flags);"
                 "typedef struct { uint64_t entries, kept, paired, restarts, children, ended,"
                 " elsewhere, misses, evicted, not_kept, resolves, call_key, pending; }"
                 " PandaSyscallStats;"
                 "void panda_syscall_stats(PandaSyscallStats *out);")
        # the plugin's handle also finds the engine's functions (its dependency)
        self.lib = ffi.dlopen(os.path.join(panda.get_plugin_path(),
                                           f"libpanda-syscalls2_{arch}-softmmu.so"))
        self.ffi = ffi
        self.lock = threading.Lock()
        self.gen, self.armed, self.toggling, self.toggled_run = 0, True, False, False
        self.toggled = [0.0]                # [gen // 2]: when the generation began
        # [gen // 2]: a time by which the engine had applied the toggle (sure_armed), and the
        # vCPU that toggled with the generation it waits for
        self.applied, self.applied_wait = {0: 0.0}, None
        self.arm_calls = set()              # ids of the calls whose entry armed the returns
        self.on = False
        self.events = []
        self.children = 0
        self.child_ids = set()              # ids of the calls whose child return was delivered
        self.tls = threading.local()        # cffi releases the GIL in the call: per-vCPU buffers
        self.typed = defaultdict(list)      # (id, ENTER or RETURN): [(name, args)]
        self.typed_nr = {}                  # ABI: {number: subscribed name}
        self.scv_ids = set()                # ppc64: the calls made by scv
        self.scv_call = False
        if MODE == "typed":
            self.subscribe_typed()
        if MODE != "context":
            @panda.ppp("syscalls2", "on_all_sys_enter", name="truth_enter")
            def enter(cpu, pc, no):
                if self.on:
                    self.record(ENTER, cpu, pc, None, no)

            @panda.ppp("syscalls2", "on_all_sys_return", name="truth_return")
            def ret(cpu, pc, no):
                if self.on:
                    self.record(RETURN, cpu, pc, None, no)
            return

        @panda.ppp("syscalls2", "on_all_sys_enter2", name="truth_enter")
        def enter(cpu, pc, call, ctx):
            if self.on:
                self.record(ENTER, cpu, pc, ctx)

        @panda.ppp("syscalls2", "on_all_sys_return2", name="truth_return")
        def ret(cpu, pc, call, ctx):
            if self.on:
                self.record(RETURN, cpu, pc, ctx)
        # TOGGLE: the cffi callback, kept alive while it is removed
        self.ret_cb = panda.ppp_registered_cbs["truth_return"][0]

    def subscribe_typed(self):
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "plugins", "syscalls2",
                            "generated-in")
        line = re.compile(r"(\d+) .+ (\w+) ?\(.*\);")
        for abi, (table, base) in PROTOTYPES.items():
            nrs = {}
            for ln in open(os.path.join(root, f"linux_{table}_prototypes.txt")):
                m = line.match(ln)
                if m and m.group(2) in TYPED and base <= int(m.group(1)) < base + 1000:
                    nrs[int(m.group(1))] = m.group(2)
            self.typed_nr[abi] = nrs
        names = sorted({n for nrs in self.typed_nr.values() for n in nrs.values()})
        self.typed_types = {}
        for name in names:
            try:
                ctype = panda.ffi.typeof(f"on_{name}_enter_t")
            except Exception:
                continue                    # not this target's
            # each argument's width in the callback's type
            self.typed_types[name] = [64 if a.cname in ("uint64_t", "int64_t") else 32
                                      for a in ctype.args[2:]]
            for kind, suffix in ((ENTER, "enter"), (RETURN, "return")):
                def cb(cpu, pc, *args, _name=name, _kind=kind):
                    if self.on:
                        self.record_typed(_kind, cpu, _name, args)
                panda.ppp("syscalls2", f"on_{name}_{suffix}", name=f"typed_{name}_{suffix}")(cb)

    def record_typed(self, kind, cpu, name, args):
        t = self.tls
        if not hasattr(t, "idp"):
            t.idp, t.flp = self.ffi.new("uint64_t *"), self.ffi.new("uint32_t *")
        if not self.lib.syscalls2_current_call(
                self.ffi.cast("void *", int(panda.ffi.cast("uintptr_t", cpu))), t.idp, t.flp):
            self.typed[(None, kind)].append((name, list(args)))
            return
        if t.flp[0] & CHILD:
            return
        self.typed[(t.idp[0], kind)].append((name, list(args)))

    def on_all_abi(self, kind, cpu, pc, no):
        """SC2_MODE all and typed: (ABI, vDSO entry) of a call, from the trap: at a return, @pc
        is where it returned, after the trap (x86: 2 bytes; a vDSO call: past the int $0x80
        after it)"""
        env = panda.cpu_env(cpu)
        if arch in ("x86_64", "i386"):
            # int $0x80 (from any task, and after a vDSO entry, where its returns land)
            int80 = bytes(panda.virtual_memory_read(cpu, pc - 2 if kind == RETURN else pc, 2)) \
                == b"\xcd\x80"
            if int80:
                return ABI_I386, False
            if arch == "x86_64" and env.hflags & (1 << 15):     # HF_CS64: a 64-bit task
                return ABI_X86_64, False
            return ABI_I386, kind == ENTER                      # a vDSO entry
        if arch == "aarch64":
            return (ABI_AARCH64 if env.aarch64 else ABI_ARM), False
        if arch == "arm":
            return ABI_ARM, False
        if arch == "riscv64":
            return ABI_RISCV64, False
        if arch == "riscv32":
            return ABI_RISCV32, False
        if arch == "loongarch64":
            return ABI_LOONGARCH64, False
        if arch.startswith("mips"):
            return (ABI_O32 if 4000 <= no < 5000 else ABI_N32 if 6000 <= no < 7000 else ABI_N64), False
        if arch.startswith("ppc"):
            return (ABI_PPC64 if arch.startswith("ppc64") and env.msr >> 63 else ABI_PPC32), False
        return None, False

    def regs(self, cpu, abi, pc, vdso):
        env = panda.cpu_env(cpu)
        if abi == ABI_X86_64:
            r = env.regs
            return [r[7], r[6], r[2], r[10], r[8], r[9]], r[0]
        if abi == ABI_I386:
            r = env.regs
            a = [r[3] & M32, r[1] & M32, r[2] & M32, r[6] & M32, r[7] & M32, r[5] & M32]
            if vdso:
                # where the kernel reads them: syscall (0f 05) loses ecx, so __kernel_vsyscall
                # passes argument 2 in ebp; argument 6 is ebp as it pushed it, at the user stack
                # pointer (sysenter: in ebp; syscall: esp)
                syscall = bytes(panda.virtual_memory_read(cpu, pc, 2)) == b"\x0f\x05"
                if syscall:
                    a[1] = r[5] & M32
                sp = (r[4] if syscall else r[5]) & M32
                a[5] = int.from_bytes(bytes(panda.virtual_memory_read(cpu, sp, 4)), "little")
            return a, r[0] & M32
        if abi == ABI_AARCH64:
            return [env.xregs[i] for i in range(6)], env.xregs[0]
        if abi in (ABI_RISCV64, ABI_RISCV32):
            return [env.gpr[10 + i] for i in range(6)], env.gpr[10]
        if abi == ABI_LOONGARCH64:
            return [env.gpr[4 + i] for i in range(6)], env.gpr[4]
        if abi in (ABI_O32, ABI_N64, ABI_N32):
            g, m = env.active_tc.gpr, mask_of(abi)
            a = [g[4 + i] & m for i in range(6)]
            if abi == ABI_O32:
                # arguments 5 and 6 on the user stack, 16 and 20 bytes above $sp
                for k, off in ((4, 16), (5, 20)):
                    try:
                        a[k] = int.from_bytes(bytes(panda.virtual_memory_read(cpu, (g[29] + off) & M32, 4)),
                                              BYTE_ORDER)
                    except ValueError:
                        # not in the TLB (MIPS reaches user memory through it only): unknown,
                        # as for syscalls2 and the engine, which read it the same way
                        a[k] = None
            ret = g[2] & m
            return a, (-ret & m) if g[7] & m else ret   # $a3: an error, $v0 its number
        if abi in (ABI_PPC32, ABI_PPC64):
            m = mask_of(abi)
            ret = env.gpr[3] & m
            if self.scv_call:
                # scv: an error is -errno in r3, and CR0.SO is whatever the call left
                return [env.gpr[3 + i] & m for i in range(6)], ret
            return [env.gpr[3 + i] & m for i in range(6)], (-ret & m) if env.crf[0] & 1 else ret
        return [env.regs[i] & M32 for i in range(6)], env.regs[0] & M32

    def record(self, kind, cpu, pc, ctx, on_all_no=None):
        w = self.applied_wait
        if w is not None and w[0] == cpu.cpu_index:
            # the toggling vCPU's next event: the engine's work for the toggle is done
            self.applied_wait = None
            self.applied[w[1]] = time.monotonic()
        t = self.tls
        if not hasattr(t, "idp"):
            t.idp, t.flp = self.ffi.new("uint64_t *"), self.ffi.new("uint32_t *")
        if not self.lib.syscalls2_current_call(
                self.ffi.cast("void *", int(panda.ffi.cast("uintptr_t", cpu))), t.idp, t.flp):
            return
        if t.flp[0] & CHILD:
            self.children += 1
            self.child_ids.add(t.idp[0])
            return
        if ctx is None:
            # the callback's target_ulong number is syscall_ctx_t.no (an int) sign-extended
            bits = 32 if arch in ("i386", "arm", "mipsel", "mips", "ppc") else 64
            no = on_all_no - (1 << bits) if on_all_no >= 1 << (bits - 1) else on_all_no
            abi, vdso = self.on_all_abi(kind, cpu, pc, no)
            if abi is None:
                return
            arg6 = None
        else:
            abi = PROFILE_ABI.get(ctx.profile)
            if abi is None:
                return
            no = ctx.no
            vdso = arch in ("x86_64", "i386") and ctx.profile == PROFILE_VDSO
            # syscalls2's own decoding of mmap2's argument 6 (the one in ebp, or on the stack)
            arg6 = int.from_bytes(bytes(list(ctx.args[5])[:4]), "little") \
                if kind == ENTER and abi == ABI_I386 and ctx.no == MMAP2 else None
        self.scv_call = False
        if abi == ABI_PPC64:
            if kind == ENTER:
                # the entry's pc is the instruction's, or the one after it
                for at in (pc, pc - 4):
                    try:
                        if int.from_bytes(bytes(panda.virtual_memory_read(cpu, at, 4)), BYTE_ORDER) == SCV:
                            self.scv_ids.add(t.idp[0])
                            break
                    except ValueError:
                        pass
            self.scv_call = t.idp[0] in self.scv_ids
        args, ret = self.regs(cpu, abi, pc, vdso and kind == ENTER)
        now = time.monotonic()
        self.events.append(Event(kind, abi, cpu.cpu_index, vdso, t.idp[0], no,
                                 args if kind == ENTER else [0] * 6, pc, ret if kind == RETURN else 0,
                                 arg6, t.flp[0], self.gen, now))
        if kind == ENTER and self.toggling and now - self.toggled[-1] > TOGGLE_MS / 1000:
            self.toggle(cpu=cpu.cpu_index, call=t.idp[0])

    def toggle(self, armed=None, cpu=None, call=None):
        """Remove the return callback, or add it again (TOGGLE), from a vCPU's callback; the
        generation is odd while it changes, and toggled[gen] the time it became gen"""
        # from a callback, never wait: another vCPU may hold the lock while syscalls2 waits for
        # this vCPU's delivery to end
        if not self.lock.acquire(blocking=armed is not None):
            return
        try:
            want = not self.armed if armed is None else armed
            if want == self.armed:
                return
            self.gen += 1
            ppp = panda.plugins["syscalls2"]
            if want:
                ppp.ppp_add_cb_on_all_sys_return2(self.ret_cb)
            else:
                ppp.ppp_remove_cb_on_all_sys_return2(self.ret_cb)
            self.armed = want
            self.gen += 1
            self.toggled.append(time.monotonic())
            if cpu is not None:
                self.applied_wait = (cpu, self.gen // 2)
                if want and call is not None:
                    self.arm_calls.add(call)    # its entry callback armed the returns
        finally:
            self.lock.release()

    def sure_armed(self, t, tn):
        """Was the return callback there from the call t's entry to the task's next entry tn,
        and had the engine applied the arm when t entered?

        Adding the callback arms the engine's returns from the toggling vCPU's callback, but
        the engine applies it later, as safe work with the vCPUs stopped (a translation flush,
        then every pending call dropped): a call entered before that work ran is dropped
        without a return. That work usually runs well under a millisecond after the toggle, but
        it waits for every vCPU to leave its translated code (one may be waiting in a Python
        callback), and on a loaded host it took up to 6 ms (riscv64, 4 vCPUs), so a fixed margin
        is not enough. The toggling vCPU runs nothing until the work is done, so its next event
        comes after it (applied); a vCPU's entry callback ends before the work can start, so an
        entry recorded after that event was made after the arm took effect.

        The call whose entry callback armed the returns is armed too: its vCPU runs nothing
        before that work, which keeps the call, so its return is delivered (the callback must
        stay until the task's next entry, as for the others)."""
        if not self.toggled_run:
            return True
        if t.id in self.arm_calls:
            return tn is not None and tn.gen == t.gen + 2 and tn.gen % 4 == 0
        applied = self.applied.get(t.gen // 2)
        return (tn is not None and t.gen == tn.gen and t.gen % 4 == 0 and
                applied is not None and t.t > applied)

    def start(self, toggling=False):
        self.gen, self.toggled = 0, [time.monotonic()]
        self.applied, self.applied_wait = {0: self.toggled[0]}, None
        self.arm_calls = set()              # ids of the calls whose entry armed the returns
        self.toggling = self.toggled_run = toggling
        self.events = []
        self.typed = defaultdict(list)
        self.on = True

    def stop(self):
        self.toggling = False
        self.on = False
        self.toggle(armed=True)
        return (self.events, dict(self.typed)), 0

    def stats(self):
        s = self.ffi.new("PandaSyscallStats *")
        self.lib.panda_syscall_stats(s)
        return {k: getattr(s, k) for k in ("entries", "kept", "paired", "restarts", "children",
                                           "ended", "elsewhere", "misses", "evicted", "not_kept",
                                           "resolves", "call_key", "pending")}


trace = Sc2Trace()

LINE = re.compile(r"^\s*(.*)-(\d+)\s+\[(\d+)\]\s+\S+\s+(\d+): sys_(enter|exit): NR (-?\d+) "
                  r"(?:\(([0-9a-f, ]*)\)|= (-?\d+))$")


def program(name, build):
    return base64.b64decode(importlib.import_module(f"{name}_programs").PROGRAMS[build])


def mask_of(abi):
    return M32 if abi in (ABI_I386, ABI_ARM, ABI_O32, ABI_PPC32, ABI_N32, ABI_RISCV32) else M64


def run(name, progs, cmd, ncpu):
    """Run cmd inside both windows; (ftrace events per CPU, syscalls2 events, lost, overruns, rc)."""
    for prog, build in progs:
        agent.put(f"/tmp/{prog}", program(prog, build))
    trace.start(toggling=name == TOGGLE)
    progress(f"{name}: {cmd[:60]}")
    # TOGGLE takes seconds, unless the flushes starve the guest (its docstring): 3 minutes
    status, out = agent.run(f"echo > {T}/trace; echo 1 > {T}/tracing_on; {cmd}; rc=$?; "
                            f"echo 0 > {T}/tracing_on; echo rc=$rc",
                            timeout=180 if name == TOGGLE else 600)
    rc = out.decode(errors="replace").rsplit("rc=", 1)[-1].strip()
    trap, lost = trace.stop()
    ftrace, overrun = {}, {}
    for c in range(ncpu):
        agent.run(f"cat {T}/per_cpu/cpu{c}/trace > /tmp/trace")
        text = agent.get("/tmp/trace").decode(errors="replace")
        stats = agent.get(f"{T}/per_cpu/cpu{c}/stats").decode()
        overrun[c] = sum(int(m) for m in re.findall(r"(?:overrun|dropped events): (\d+)", stats))
        evs = []
        for line in text.splitlines():
            m = LINE.match(line)
            if not m:
                continue
            comm, pid, cpu, ts, kind, nr, args, ret = m.groups()
            evs.append(dict(comm=comm.strip(), pid=int(pid), cpu=VCPU[int(cpu)], ts=int(ts),
                            kind=kind, nr=int(nr), args=[int(a, 16) for a in args.split(", ")] if args else None,
                            ret=int(ret) if ret is not None else None, i=len(evs)))
        ftrace[VCPU[c]] = evs
    if arch == "aarch64":
        # Before syscall_get_return_value sign-extended a compat task's x0, an arm64 kernel's
        # sys_exit reported a 32-bit task's error zero-extended (Linux 4.19, for one).
        for evs in ftrace.values():
            for f in evs:
                if f["kind"] == "exit" and (1 << 32) - 4096 <= f["ret"] < (1 << 32):
                    f["ret"] -= 1 << 32
    if arch.startswith("mips"):
        rets = [f["ret"] for evs in ftrace.values() for f in evs if f["kind"] == "exit"]
        if any(-1133 <= r < 0 for r in rets):
            MIPS_POSITIVE_ERRORS[0] = False
        elif MIPS_POSITIVE_ERRORS[0] is None and any(-r in RESTART for r in rets):
            MIPS_POSITIVE_ERRORS[0] = True
            print("syscall_truth: this kernel's sys_exit tracepoint gives MIPS errors as positive "
                  "numbers: its exits are compared with either sign")
        if MIPS_POSITIVE_ERRORS[0]:
            for evs in ftrace.values():
                for f in evs:
                    if f["kind"] == "exit" and -f["ret"] in RESTART:
                        f["ret"], f["ret_positive"] = -f["ret"], True
    return ftrace, trap, lost, overrun, rc


def same_enter(f, t):
    """Is the kernel's enter f syscalls2's enter t?"""
    mask = mask_of(t.abi)
    return ((f["nr"] - t.num) & mask) == 0 and all(b is None or ((a - b) & mask) == 0
                                                   for a, b in zip(f["args"], t.args))


def align(F, Tc):
    """Walk the kernel's enters F against syscalls2's Tc from the first offset where they agree;
    ({index in F: index in Tc}, [differences])."""
    def agree(i, j, k=16):
        return all(same_enter(F[i + d], Tc[j + d]) for d in range(min(k, len(F) - i, len(Tc) - j)))

    start = next((j for j in range(len(Tc)) if same_enter(F[0], Tc[j]) and agree(0, j)), None)
    if start is None:
        return {}, [("no offset in syscalls2's enters matches the kernel's first ones",
                     fmt_f(F[0]), len(Tc))]
    pairs, diffs, i, j = {}, [], 0, start
    while i < len(F) and j < len(Tc):
        if same_enter(F[i], Tc[j]):
            pairs[i] = j
            i, j = i + 1, j + 1
            continue
        extra = next((k for k in range(1, 32) if j + k < len(Tc) and agree(i, j + k, 4)), None)
        missing = next((k for k in range(1, 32) if i + k < len(F) and agree(i + k, j, 4)), None)
        ctx = dict(kernel=[fmt_f(x) for x in F[max(i - 2, 0):i + 3]],
                   trap=[fmt_t(x) for x in Tc[max(j - 2, 0):j + 3]])
        if extra is not None and (missing is None or extra <= missing):
            diffs.append((f"syscalls2 has {extra} enter(s) the kernel doesn't", ctx))
            j += extra
        elif missing is not None:
            diffs.append((f"syscalls2 is missing {missing} enter(s)", ctx))
            i += missing
        else:
            diffs.append(("different", ctx))
            i, j = i + 1, j + 1
    if i < len(F):
        diffs.append((f"syscalls2's enters end {len(F) - i} before the kernel's",
                      [fmt_f(x) for x in F[i:i + 3]]))
    return pairs, diffs


def fmt_f(f):
    if f["kind"] == "enter":
        return f"{f['comm']}-{f['pid']} enter {f['nr']} ({', '.join(hex(a) for a in f['args'])})"
    return f"{f['comm']}-{f['pid']} exit {f['nr']} = {f['ret']}"


def fmt_t(t):
    kind = {ENTER: "enter", RETURN: "return"}[t.kind]
    return (f"#{t.id} {kind} abi={t.abi} nr={t.num} "
            f"({', '.join('?' if a is None else hex(a) for a in t.args)}) pc={t.pc:#x}"
            + (f" = {t.ret}" if t.kind == RETURN else ""))


def check_typed(p, ftrace, trap, trap_of, by_id, typed):
    """SC2_MODE=typed: each subscribed call has its own enter callback once, with the kernel's
    arguments, and its own return callback once (the same arguments) if it returned; no own
    callback outside a delivery"""
    bad, n = [], 0
    for (c, i), t in trap_of.items():
        f = ftrace[c][i]
        name = trace.typed_nr.get(t.abi, {}).get(t.num)
        if name not in trace.typed_types:
            name = None
        got = typed.get((t.id, ENTER), [])
        rets = [r for r in by_id.get(t.id, [])]
        got_r = typed.get((t.id, RETURN), [])
        if name is None:
            if got or got_r:
                bad.append((fmt_f(f), "own callbacks for a call not subscribed", got, got_r))
            continue
        n += 1
        if len(got) != 1 or got[0][0] != name:
            bad.append((fmt_f(f), f"want one {name} enter", got))
            continue
        args = got[0][1]
        for k, (a, w) in enumerate(zip(args, trace.typed_types[name])):
            if t.args[k] is None:
                continue                    # MIPS o32 5th/6th not readable: unknown
            m = M32 if w == 32 or mask_of(t.abi) == M32 else M64
            if (a - f["args"][k]) & m:
                bad.append((fmt_f(f), f"argument {k}", hex(a & m), hex(f["args"][k] & m)))
                break
        if len(got_r) != len(rets) or any(r[0] != name or r[1] != args for r in got_r):
            bad.append((fmt_f(f), f"want {len(rets)} {name} return(s) with the entry's arguments",
                        got_r))
    # outside a delivery; (the calls not in the window are its edges' on some vCPU: a return of a
    # call entered before it, an entry its stop interrupted; ids are not ordered across vCPUs)
    stray = [k for k in typed if k[0] is None]
    C.check(p + "typed callbacks: each subscribed call's own, with the kernel's arguments",
            n >= 20 and not bad and not stray, dict(calls=n, nbad=len(bad), bad=bad[:5], stray=stray[:5]))


def check(name, ftrace, trap, lost, overrun):
    p = f"{name}: "
    trap, typed = trap
    C.check(p + "nothing was lost (ftrace overruns)",
            lost == 0 and not any(overrun.values()), dict(lost=lost, overrun=overrun))
    enters = defaultdict(list)                  # cpu: [enter]
    by_id = defaultdict(list)                   # id: [return]
    for e in trap:
        if e.kind == ENTER:
            enters[e.cpu].append(e)
        else:
            by_id[e.id].append(e)

    # Each task's events in the order they happened (the counter clock).
    tasks = defaultdict(list)
    for c, evs in ftrace.items():
        for f in evs:
            tasks[f["pid"]].append(f)
    for evs in tasks.values():
        evs.sort(key=lambda f: (f["ts"], f["cpu"], f["i"]))
        if arch == "arm":
            # A 32-bit ARM kernel restarts a call that has no signal handler to run without
            # returning to user mode: its -ERESTART* exit is followed at once by the restart's
            # enter (restart_syscall, 0, for -ERESTART_RESTARTBLOCK), which no trap makes. The
            # task sees one call, which returns the restart's value.
            for k in range(len(evs) - 1):
                f, g = evs[k], evs[k + 1]
                if (f["kind"] == "exit" and f["ret"] in RESTART and g["kind"] == "enter" and
                        g["nr"] == (0 if f["ret"] == -516 else f["nr"])):
                    g["krestart"] = True

    # Enters, CPU by CPU.
    trap_of = {}                                # (cpu, ftrace index): enter
    n_enters, enter_diffs = 0, []
    for c, evs in ftrace.items():
        F = [f for f in evs if f["kind"] == "enter" and not f.get("krestart")]
        if not F:
            continue
        n_enters += len(F)
        pairs, diffs = align(F, enters.get(c, []))
        enter_diffs += [(c, *d) for d in diffs]
        for i, j in pairs.items():
            trap_of[(c, F[i]["i"])] = enters[c][j]
    C.check(p + "on every vCPU the kernel's enters are syscalls2's, in order",
            n_enters and not enter_diffs, enter_diffs[:10])
    if name == "i386 program":
        # 200 rounds of 6 calls and a fork through __kernel_vsyscall, under syscalls2's i386 profile
        vdso = [e for e in trap if e.kind == ENTER and e.vdso]
        C.check(p + "syscalls2 reports the calls made through the vDSO", len(vdso) >= 1200,
                len(vdso))
        bad6 = []
        for (c, i), t in trap_of.items():
            if t.sc2arg6 is not None:
                f = ftrace[c][i]
                if t.sc2arg6 != f["args"][5]:
                    bad6.append((fmt_f(f), t.sc2arg6))
        n6 = sum(1 for t in trap_of.values() if t.sc2arg6 is not None)
        if MODE == "context":
            C.check(p + "mmap2's argument 6, as syscalls2 decodes it, is the kernel's",
                    n6 >= 400 and not bad6, dict(calls=n6, bad=bad6[:5]))

    # Returns, call by call.
    bad, counted = defaultdict(list), defaultdict(int)
    closed, ended_bad, execs = set(), [], 0
    vdso_restarts = 0                           # vDSO calls the kernel ended with -ERESTART*
    restarted = 0                               # calls restarted: -ERESTART*, and no return
    held = set()                                # RACE: tasks with such a call (siglongjmp loop)
    for pid, evs in tasks.items():
        for k, f in enumerate(evs):
            if f["kind"] != "enter":
                continue
            t = trap_of.get((f["cpu"], f["i"]))
            if t is None:
                continue                        # an enter syscalls2 missed: counted above
            abi, mask = t.abi, mask_of(t.abi)
            nr = t.num & mask
            vfork = nr in VFORK[abi] or (nr == CLONE[abi] and t.args[0] & CLONE_VFORK)
            if vfork:
                group = "vfork"
            elif nr == CLONE3:
                group = "clone3"            # its flags (CLONE_VFORK or not) are in memory
            elif abi == ABI_I386 and name == "x86_64 program":
                group = "int 0x80 from a 64-bit task"
            elif t.vdso:
                group = "i386 vDSO"
            else:
                group = ABI_GROUP[abi]
            counted[group] += 1
            nxt = evs[k + 1] if k + 1 < len(evs) else None
            # A task's calls are serial: its next event is this call's exit. The exit's number can
            # differ: -1 for rt_sigreturn, the i386 one after an execve of a 32-bit program.
            exit_ = nxt if nxt and nxt["kind"] == "exit" else None
            j = k + 2
            while exit_ and exit_["ret"] in RESTART and j + 1 < len(evs) and \
                    evs[j].get("krestart") and evs[j + 1]["kind"] == "exit":
                exit_, j = evs[j + 1], j + 2            # restarted in the kernel: its value
            last = j >= len(evs)
            rets = by_id.get(t.id, [])
            got = [r.ret for r in rets]
            if RACE and exit_ is not None:
                closed.add(t.id)
                execs += nr in EXECVE[abi] and exit_["ret"] == 0
                if exit_["ret"] < 0 and any(r.flags & ENDED for r in rets):
                    ended_bad.append((fmt_f(f), exit_["ret"]))
            if trace.toggled_run and not rets:
                # A signal taken as the call returns runs its handler first: the call's return is
                # seen when the handler's rt_sigreturn returns to it, after the task's next entry
                # (the handler's calls, then rt_sigreturn). Then the entry after that sigreturn.
                # A signal that became pending meanwhile (blocked while its handler ran) is
                # delivered as that rt_sigreturn returns to user mode: the handler runs again
                # first, and the call's return comes after the last run's rt_sigreturn. A run
                # again of the handler starts at its first entry's PC.
                jn, seen, first, m = j, 0, None, j
                while m < len(evs):
                    if evs[m]["kind"] != "enter":
                        m += 1
                        continue
                    tm = trap_of.get((evs[m]["cpu"], evs[m]["i"]))
                    if first is None and tm is not None:
                        first = tm.pc
                    if tm is not None and (tm.num & mask_of(tm.abi)) in SIGRETURN[tm.abi]:
                        jn = next((q for q in range(m + 1, len(evs)) if evs[q]["kind"] == "enter"),
                                  len(evs))
                        tj = trap_of.get((evs[jn]["cpu"], evs[jn]["i"])) if jn < len(evs) else None
                        if tj is None or tj.pc != first:
                            break
                        seen, m = 0, jn         # the handler again
                        continue
                    seen += 1
                    if seen == 4:               # a handler makes a few calls at most
                        break
                    m += 1
                tn = trap_of.get((evs[jn]["cpu"], evs[jn]["i"])) if jn < len(evs) else None
                if not trace.sure_armed(t, tn):
                    continue                    # the return callback may have been off
            if exit_ is None:
                if nr in NO_EXIT[abi]:
                    ok, want = not rets, "no return (it ends the task)"
                elif nxt is None:
                    continue                    # the task's last call in the window
                else:
                    ok, want = False, f"the kernel has no exit before {fmt_f(nxt)}"
            elif nr in SIGRETURN[abi] or (nr in EXECVE[abi] and exit_["ret"] == 0):
                ok, want = not rets, "no return"
            elif nr in SC2_NORETURN[abi]:
                ok, want = not rets, "no return (syscalls2's tables: panda_noreturn)"
            elif exit_["ret"] in RESTART and RACE and last:
                # the task's last event: killed in the call, it never returned to user mode
                ok, want = not rets, f"no return (killed: {exit_['ret']})"
            elif exit_["ret"] in RESTART:
                vdso_restarts += t.vdso
                restarted += not rets and not last
                if not rets and not last:
                    held.add(pid)
                ok = len(rets) <= 1 and (not rets or ((rets[0].ret + EINTR) & mask) == 0 or
                                         (exit_.get("ret_positive") and ((rets[0].ret + exit_["ret"]) & mask) == 0))
                want = f"none (a restart) or -EINTR ({exit_['ret']})"
            elif not rets and last:
                continue                        # the task may have died before user mode (a group
                                                # exit), or not got there by the window's end
            elif not rets and RACE and name == "siglongjmp loop":
                # it completed, but a signal came before its return reached user mode, and the
                # handler jumped out: its return value is in the abandoned signal frame
                JUMPED[name] = JUMPED.get(name, 0) + 1
                continue
            elif not rets and EVICT:
                MISSING[0] += 1                 # evicted from a full set: no return, never a wrong one
                continue
            else:
                ok = len(rets) == 1 and (((rets[0].ret - exit_["ret"]) & mask) == 0 or
                                         (MIPS_POSITIVE_ERRORS[0] and 0 < exit_["ret"] <= 1133 and
                                          ((rets[0].ret + exit_["ret"]) & mask) == 0))
                want = exit_["ret"]
            if not ok:
                bad[group].append((fmt_f(f), dict(want=want, syscalls2=got)))
    # How spread the workload was: enters per vCPU, and calls that returned on another vCPU.
    if RACE and name.startswith("return paths"):
        # CHILD returns of the calls whose caller waits for the child (vfork, clone or clone3 with
        # CLONE_VFORK; clone3's flags are in memory, and its fork has no CHILD return): the child
        # comes back to user mode while the call is still pending, so each is reported. A
        # CLONE_VM thread's is reported only if it runs before its caller returns.
        def vfork_like(e):
            nr = e.num & mask_of(e.abi)
            return nr in VFORK[e.abi] or nr == CLONE3 or (nr == CLONE[e.abi] and e.args[0] & CLONE_VFORK)
        R[name + " vfork children"] = sum(1 for e in trap if e.kind == ENTER and vfork_like(e) and
                                          e.id in trace.child_ids)
    cpu_of = {e.id: e.cpu for e in trap if e.kind == ENTER}
    moved = sum(1 for e in trap if e.kind == RETURN and cpu_of.get(e.id, e.cpu) != e.cpu)
    for group, n in counted.items():
        C.check(p + f"{group}: each call's return is the kernel's", not bad[group],
                f"{len(bad[group])} of {n} calls: {bad[group][:5]}")
    if RACE:
        twice = {i: [fmt_t(r) for r in v] for i, v in by_id.items() if len(v) > 1}
        C.check(p + "no call's return is delivered twice", not twice,
                dict(n=len(twice), first=list(twice.items())[:3]))
        stale = [fmt_t(r) for i, v in by_id.items() if i in CLOSED for r in v]
        C.check(p + "no return of a call the kernel ended in an earlier workload", not stale,
                dict(n=len(stale), first=stale[:5]))
        C.check(p + "no ENDED for a call the kernel failed", not ended_bad,
                dict(n=len(ended_bad), first=ended_bad[:5]))
        CLOSED.update(closed)
    if MODE == "typed":
        check_typed(p, ftrace, trap, trap_of, by_id, typed)
    if name == "i386 program":
        # the reads ended by signals (EINTR), the wait4 restarted at the vDSO's int $0x80
        C.check(p + "signals interrupted calls made through the vDSO", vdso_restarts >= 11,
                vdso_restarts)
    R[name + " execs"] = execs
    R[name + " held"] = len(held)
    return n_enters, dict(sorted((c, len(v)) for c, v in enters.items())), moved, restarted


R = {}
VCPU = {}                                       # the kernel's CPU number: its vCPU's index


@panda.queue_blocking
def drive():
    machine.revert(panda, agent)
    R["cpu"] = agent.run("grep -m1 vendor_id /proc/cpuinfo; uname -m")[1].decode()
    ncpu = int(agent.run("nproc")[1])
    R["ncpu"] = ncpu
    # Linux numbers its CPUs from the one it booted on. On riscv that is the hart OpenSBI's
    # boot-hart lottery picked, so CPU 0 can be any hart; a vCPU's index is its hart id.
    VCPU.update((c, c) for c in range(ncpu))
    if arch in ("riscv64", "riscv32"):
        info = agent.run("cat /proc/cpuinfo")[1].decode()
        VCPU.update((int(c), int(h)) for c, h in
                    re.findall(r"^processor\s*:\s*(\d+)\s*\nhart\s*:\s*(\d+)", info, re.M))
        R["harts"] = dict(VCPU)
    # The counter clock orders the events of all CPUs. A clock can tick too coarsely for that: a
    # 32-bit MIPS SMP kernel's sched_clock counts jiffies (4 ms), and a task that moves to another
    # CPU within one tick would have its events merged out of order.
    agent.run(f"echo 0 > {T}/tracing_on; echo {32768 // ncpu} > {T}/buffer_size_kb; "
              f"echo counter > {T}/trace_clock; echo 8192 > {T}/saved_cmdlines_size; "
              f"echo 1 > {T}/events/raw_syscalls/enable")
    for name, progs, cmd in WORKLOADS[arch]:
        st0 = trace.stats()
        try:
            R[name] = run(name, progs, cmd, ncpu)
        except TimeoutError as e:
            # the guest stopped answering: the workloads before it still get their checks
            R[name + " hung"] = str(e)
            break
        st1 = trace.stats()
        R[name + " stats"] = {k: st1[k] - st0[k] for k in st1}
        R[name + " toggle"] = (trace.toggled_run, list(trace.toggled), dict(trace.applied))
    R["stats"] = trace.stats()
    trace.toggling = False
    panda.end_analysis()


panda.run()

summary = []
for name, _, _ in WORKLOADS[arch]:
    if name not in R:
        C.check(f"{name}: ran", False, R.get(name + " hung", "the guest stopped before it"))
        continue
    ftrace, trap, lost, overrun, rc = R[name]
    trace.toggled_run, trace.toggled, trace.applied = R[name + " toggle"]
    want = "3" if name.endswith("threads") else "0"
    C.check(f"{name}: the workload exited {want}", rc == want, rc)
    n, per_cpu, moved, restarted = check(name, ftrace, trap, lost, overrun)
    if RACE:
        d = R[name + " stats"]
        # the agent's own calls in flight when the counters are read: a few
        # a call of a killed task stays pending until its key is used again (or it is evicted):
        # the engine cannot tell that a task is gone
        C.check(f"{name}: the engine's pending calls are back where they were",
                d["pending"] <= 4 + KILLED.get(name, 0),
                dict(pending=d["pending"], killed=KILLED.get(name, 0), ended=d["ended"],
                     elsewhere=d["elsewhere"], evicted=d["evicted"]))
        if name in JUMPED or name == "siglongjmp loop":
            C.check(f"{name}: few calls lost to a handler jumping out after they completed",
                    JUMPED.get(name, 0) <= max(20, n // 100), dict(n=JUMPED.get(name, 0), calls=n))
        # syscalls2 delivers no return for an ENDED call: count them against the kernel's execs in
        # the window. The counters also span the agent's own execs around it: as many as in the
        # control workload ("return paths before"), and 2 more at most.
        base = R.get("return paths before stats", {}).get("ended", 0) - \
            R.get("return paths before execs", 0)
        if name not in ("return paths before", TOGGLE):     # (TOGGLE: wants toggled off)
            C.check(f"{name}: the engine ENDED no more calls than the kernel's execve succeeded",
                    d["ended"] - R[name + " execs"] <= base + 2,
                    dict(ended=d["ended"], execs=R[name + " execs"], agent=base))
        print(f"{name}: engine counters {d}")
        if name == "return paths after":
            b, a = R.get("return paths before vfork children", 0), R[name + " vfork children"]
            C.check(f"{name}: vfork children's returns are still delivered (as before the kills)",
                    a > 0 and a >= b, dict(before=b, after=a, all_before=R.get(
                        "return paths before stats", {}).get("children", 0), all_after=d["children"]))
        if name == TOGGLE:
            C.check(f"{name}: the return callback was toggled", len(trace.toggled) >= 10,
                    len(trace.toggled))
    if not EVICT and name != TOGGLE:          # TOGGLE: a call entered without the callback isn't kept
        # each call the kernel restarted (no return reported) was popped as a restart, not left
        # pending: at its restart address (the trap, or the vDSO's int $0x80 after it)
        d = R[name + " stats"]
        # (RACE: or dropped, a call the handler jumped out of; or still pending: the last such
        # call of each task is dropped only when its task enters again at that call's stack
        # pointer, which a task that then exits never does. Counted per task from the kernel's
        # trace, not from the engine's pending count: that one is global, and moves by a call or
        # two with whatever other tasks, the agent's among them, have in flight when the counters
        # are read before and after the workload.)
        held = R[name + " held"] if RACE and name == "siglongjmp loop" else 0
        C.check(f"{name}: the engine saw each restart",
                d["restarts"] + (d["evicted"] + held if RACE else 0) >= restarted,
                dict(restarted=restarted, engine=d["restarts"], dropped=d["evicted"],
                     held=held, pending=d["pending"]))
    summary.append(f"{name.replace(' ', '_')}={n}")
    print(f"{name}: kernel enters {n}; syscalls2 enters per vCPU {per_cpu}; returns on another "
          f"vCPU {moved}; restarted {restarted} in {R.get(name + ' held', 0)} tasks")
print("guest:", " ".join(R.get("cpu", "?").split()), "vCPUs:", R.get("ncpu", "?"),
      *(["CPU: hart", R["harts"]] if "harts" in R else []))
print("child returns:", trace.children, "engine:", R.get("stats"))
if EVICT:
    st = R.get("stats", {})
    C.check("the engine evicted calls from its full sets", st.get("evicted", 0) > 0, st)
    # a full set evicts its oldest call, or keeps no new one while every other way is busy or
    # being delivered on another vCPU (not_kept)
    dropped = st.get("evicted", 0) + st.get("not_kept", 0)
    C.check("every call with no return was evicted or not kept (no return lost otherwise)",
            MISSING[0] <= dropped, dict(missing=MISSING[0], evicted=st.get("evicted"),
                                        not_kept=st.get("not_kept")))
sys.exit(C.report(f"SYSCALL_TRUTH arch={arch} smp={opt.smp} mode={MODE} set={opt.set} " +
                  " ".join(summary)))
