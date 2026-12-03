"""Per-process block coverage as drcov files.

The engine records which blocks ran per process and writes DynamoRIO drcov v2 files (module table
and binary block table, which Lighthouse, Cartographer and bncov load), an edges CSV and a
summary; osi_isf is its process provider (it names the processes and their program files).

    from pandare2.drcov import DrcovCollector
    panda.load_plugin("osi", {"disable-autoload": "true"}); panda.load_plugin("osi_isf")
    cov = DrcovCollector(panda, process="md5sum", edges=True)
    cov.start()           # from the main loop or a blocking function
    ... run ...
    cov.write("out/")     # out/<name>-<pid>-<n>.drcov, .edges.csv, summary.json

A record is one process's program: the process (pid, start time) until its next exec, whatever its
address space id. A vfork child before its exec and each exec are separate records. Blocks outside every file mapping (the vDSO,
JIT code) are counted as unmapped in the summary and left out of the drcov file.
"""
import json
import os

# The top of user space per architecture: the default range of DrcovCollector.
USER_TOP = {"x86_64": 1 << 47, "aarch64": 1 << 48, "riscv64": 1 << 56, "i386": 0xc0000000,
            "arm": 0xc0000000, "mips": 0x80000000, "mipsel": 0x80000000, "mips64": 1 << 40,
            "mips64el": 1 << 40, "ppc": 0xc0000000, "ppc64": 1 << 52, "loongarch64": 1 << 47}


class DrcovCollector:
    """Block (and edge) coverage per process, written as drcov (the engine's panda_cov_procs_*).

    process: a name or a list of names (comm) to record; None records every process. Only blocks
    starting in [lo, hi) are recorded (default: all of user space). Load osi and osi_isf first.
    Call reset() after each revert_sync (the processes seen so far have ended). write(outdir)
    writes the files and returns the summary, then forgets the processes written."""

    def __init__(self, panda, process=None, lo=0, hi=None, edges=False):
        self.panda = panda
        self.want = None if process is None else [process] if isinstance(process, str) else list(process)
        self.edges = edges
        self._lo, self._hi = lo, USER_TOP[panda.arch_name] if hi is None else hi

    def start(self):
        names = self.panda.ffi.NULL if self.want is None else ",".join(self.want).encode()
        if self.panda.libpanda.panda_cov_procs_start(self._lo, self._hi, 1 if self.edges else 0, names) != 0:
            raise RuntimeError("panda_cov_procs_start: no process provider (load osi_isf first)")

    def reset(self):
        self.panda.libpanda.panda_cov_procs_reset()

    def stop(self):
        self.panda.libpanda.panda_cov_procs_stop()

    def write(self, outdir):
        if self.panda.libpanda.panda_cov_procs_write(outdir.encode()) < 0:
            raise OSError(f"panda_cov_procs_write({outdir!r}) failed")
        with open(os.path.join(outdir, "summary.json")) as f:
            return json.load(f)
