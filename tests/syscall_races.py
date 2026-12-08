"""System calls that leave a pending call behind, or return somewhere unusual, against the kernel.

Run: panda-python tests/syscall_races.py <images>/busybox-<arch>.json [--smp N] [--intel]

tests/syscall_truth.py with --set races: the same machine, ftrace reference and checks (each call
the kernel records, syscalls2 reports with its arguments, and each call's return is the kernel's),
on these workloads (tests/programs/scrace.c, run in this order):
- kill and reuse: tasks killed while blocked in read, then tasks of the same program (the kernel
  stacks reused) reading through a 1 kHz signal handler. A killed task's call gets no return.
- siglongjmp loop: a read on an empty pipe interrupted 10000 times by a handler that jumps back
  to the loop instead of returning (the call's return never comes back past its instruction).
- execve ENOENT under signals: execve of missing paths with a 1 kHz timer, so that a failed call
  often returns into the handler. No ENDED (an execve that succeeded) for a call that failed.
- vfork parent killed: 40 tasks killed while blocked in a CLONE_VFORK clone; then the return
  paths again ("return paths after"): its child returns are still delivered, as many as in
  "return paths before".
- toggled return wants (last): the return callback removed and added again every 20 ms
  (SC2_TOGGLE_MS) during a storm of calls, interrupted sleeps and 300 ms sleeps. Each return
  delivered is the kernel's, and a call made while the callback was there throughout gets its
  return. Each toggle that arms or disarms the engine's returns flushes the translated code, so a
  slow single-vCPU guest can spend all its time translating and stop answering.
Expected to fail today (PANDA_TEST's xfail): every arch fails the siglongjmp loop's returns.
And for each: no call's return is delivered twice, no return comes for a call the kernel ended in
an earlier workload, and the engine's pending calls go back to where they were.
"""
import os
import runpy
import sys

PANDA_TEST = dict(area="syscalls", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "arm", "i386", "riscv64", "mipsel", "mips", "mips64el",
                          "mips64", "ppc", "ppc64"],
                  plugins=["syscalls2"], variants=dict(smp=[1, 4], intel=[False, True]), timeout=2400,
                  # Fails today on every arch: a call whose return never comes back past its trap
                  # (the task killed, the handler longjmps out, the want toggled off) stays
                  # pending and is paired with a later return of a task with the same key, and an
                  # execve that fails into a signal handler is ENDED with no return.
                  xfail=[dict(when={}, reason="pending calls outlive their task's call: wrong or "
                              "missing returns, failed execve reported ENDED")])

here = os.path.dirname(os.path.abspath(__file__))
sys.argv = [os.path.join(here, "syscall_truth.py")] + sys.argv[1:] + ["--set", "races"]
runpy.run_path(sys.argv[0], run_name="__main__")
