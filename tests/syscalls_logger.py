"""syscalls_logger writes the guest's system calls into a SQLite database that penguin's readers
can query.

Run: panda-python tests/syscalls_logger.py <dir>/busybox-<arch>.json [--payload buffers]
     (an image from tests/mkbusybox.py; the machine is tests/testmachine.py's)

With osi_isf (the kernel's ISF next to it, as proc_filter.py finds it), the logger names each
call's process. A small workload runs in the guest: cat a file of known content, stat a path that
does not exist, `dd bs=1` from /dev/zero, and the database is checked once the plugin has
unloaded:
- the workload's calls are there (execve, open or openat, read, write, exit_group), with names
  and argument types from syscalls2 (syscall_def);
- every call that returns has its return paired with its entry (one row, ret set); the rows left
  without one are only noreturn calls, execves that succeeded and calls still blocked at the end;
- the path given to open/openat is a string payload, and execve's argv;
- payload=buffers (default here) with cap=64: dd's read of the file has a payload of its first 64
  bytes, marked truncated (cat sends it with sendfile);
- stat's -ENOENT shows as ENOENT in the `syscall` view's retno_repr, the open's path in its
  arg_repr, and the `event` view names the process (with osi);
- the errno table has the guest's numbers (MIPS's differ from the generic ones);
- nothing was dropped (on_full=wait).

--flush: the database is finished with syscalls_logger_flush() from the main loop with the
guest stopped and the plugin still loaded, instead of by unloading the plugin while it runs.
"""
import argparse
import os
import sqlite3
import sys
import tempfile
import threading

from testlib import Checks, progress
from testmachine import Agent, Machine

PANDA_TEST = dict(area="syscalls", tier="guest", fixture="testmachine",
                  arches=["x86_64", "aarch64", "riscv64", "mips64el", "mips64", "ppc64", "loongarch64"],
                  plugins=["syscalls2", "syscalls_logger", "osi", "osi_isf"], timeout=900)

ap = argparse.ArgumentParser()
ap.add_argument("image")
ap.add_argument("--payload", default="buffers", choices=["none", "strings", "buffers"])
ap.add_argument("--db", help="database path (default: a temporary file, removed)")
ap.add_argument("--flush", action="store_true",
                help="finish the database with syscalls_logger_flush() (guest stopped), not by unloading")
opt = ap.parse_args()

CAP = 64
DATA = bytes((i * 7 + 3) % 251 for i in range(1000))
COUNT = 200

m = Machine(opt.image)
args = m.image["extra_args"]
kernel = args[args.index("-kernel") + 1]
isf = os.path.join(os.path.dirname(kernel),
                   f"cosi.{os.path.basename(kernel).rsplit('.', 1)[1]}.json.xz")
panda = m.panda()
arch = m.arch
C = Checks(arch)
agent = Agent(panda)
tmpdir = tempfile.mkdtemp(prefix="syscalls_logger-")
db_path = opt.db or os.path.join(tmpdir, "syscalls.db")

osi = os.path.isfile(isf)
if osi:
    panda.load_plugin("osi", {"disable-autoload": "true"})
    panda.load_plugin("osi_isf", {"isf": isf})
panda.load_plugin("syscalls2", {"load-info": True})
panda.load_plugin("syscalls_logger", {"db": db_path, "payload": opt.payload, "cap": CAP})


@panda.queue_blocking
def drive():
    m.revert(panda, agent)
    agent.put("/tmp/sl_data", DATA, 0o644)
    progress("workload")
    agent.run("cat /tmp/sl_data > /dev/null; dd if=/tmp/sl_data of=/dev/null bs=1000 count=1 "
              "2>/dev/null; stat /tmp/sl_missing 2>/dev/null; "
              f"dd if=/dev/zero of=/dev/null bs=1 count={COUNT} 2>/dev/null")
    if not opt.flush:
        # unloaded while the machine runs: its uninit (the database's end) runs from the main loop
        panda.unload_plugin("syscalls_logger")
        agent.run("true")
    else:
        # the guest stopped, the plugin loaded: the main loop runs flush once the vCPUs are paused
        logger, done = panda.plugins["syscalls_logger"], threading.Event()

        def flush():
            flushed.extend([logger.syscalls_logger_flush(), logger.syscalls_logger_flush()])
            done.set()
        panda.vm_stop()
        panda.queue_main_loop_wait_fn(flush)
        done.wait(120)
    panda.end_analysis()


flushed = []
panda.run()
progress("run over")
if opt.flush:
    C.check("syscalls_logger_flush() finishes the database once",
            flushed == [True, False], flushed)

db = sqlite3.connect(db_path)
q = lambda sql, *a: db.execute(sql, a).fetchall()
meta = dict(q("SELECT key, value FROM meta"))
print("meta", meta)
C.check("the plugin finished the database (meta)", meta.get("plugin") == "syscalls_logger", meta)

names = {r[0]: r[1] for r in q("SELECT d.name, count(*) FROM call c JOIN syscall_def d "
                                "ON d.abi = c.abi AND d.nr = c.nr GROUP BY d.name")}
opens = [n for n in ("sys_open", "sys_openat") if n in names]
C.check("the workload's calls are there", opens and all(n in names for n in (
    "sys_execve", "sys_read", "sys_write", "sys_exit_group")), sorted(names))

F_NORETURN, F_UNPAIRED, ENDED = 1 << 8, 1 << 9, 1 << 5
total = q("SELECT count(*) FROM call")[0][0]
noret = q("SELECT count(*) FROM call WHERE ret IS NULL")[0][0]
bad = q("SELECT d.name, c.flags FROM call c LEFT JOIN syscall_def d ON d.abi = c.abi AND d.nr = c.nr"
        " WHERE c.ret IS NULL AND NOT (c.flags & ?) AND NOT (c.flags & ?)"
        " AND NOT (c.flags & ?)", F_NORETURN, ENDED, F_UNPAIRED)
unp = q("SELECT d.name FROM call c LEFT JOIN syscall_def d ON d.abi = c.abi AND d.nr = c.nr"
        " WHERE c.flags & ?", F_UNPAIRED)
C.check("returns are paired: a call without ret is noreturn, an ended execve or left blocked",
        total > 2 * COUNT and not bad and len(unp) <= 8, dict(total=total, noret=noret, bad=bad[:5],
                                                              unpaired=unp))
C.check("exit_group is logged at its entry (noreturn)",
        q("SELECT count(*) FROM call c JOIN syscall_def d ON d.abi = c.abi AND d.nr = c.nr"
          " WHERE d.name = 'sys_exit_group' AND c.flags & ?", F_NORETURN)[0][0] > 0)
C.check("a successful execve is logged, ended",
        q("SELECT count(*) FROM call c JOIN syscall_def d ON d.abi = c.abi AND d.nr = c.nr"
          " WHERE d.name = 'sys_execve' AND c.flags & ?", ENDED)[0][0] > 0)

dd_reads = q("SELECT count(*) FROM call c JOIN syscall_def d ON d.abi = c.abi AND d.nr = c.nr"
             " WHERE d.name = 'sys_read' AND c.arg2 = 1 AND c.ret = 1")[0][0]
C.check(f"dd's {COUNT} one-byte reads each returned 1", dd_reads >= COUNT, dd_reads)

opened = q("SELECT c.id, c.ret, d.name FROM call c JOIN syscall_def d ON d.abi = c.abi AND d.nr = c.nr"
           " JOIN payload p ON p.call_id = c.id AND p.dir = 0"
           " WHERE d.name IN ('sys_open', 'sys_openat') AND CAST(p.data AS TEXT) = '/tmp/sl_data'")
if opt.payload == "none":
    C.check("payload=none: no payloads", q("SELECT count(*) FROM payload")[0][0] == 0)
else:
    C.check("open's path is a string payload, and the open succeeded",
            opened and opened[0][1] is not None and opened[0][1] >= 0, opened)
    argv = q("SELECT p.data FROM call c JOIN syscall_def d ON d.abi = c.abi AND d.nr = c.nr"
             " JOIN payload p ON p.call_id = c.id WHERE d.name = 'sys_execve' AND p.arg = 1")
    C.check("execve's argv is a payload (NUL-separated)",
            any(b"cat\0/tmp/sl_data\0" in a[0] for a in argv), [a[0][:40] for a in argv][:4])
if opt.payload == "buffers":
    rd = q("SELECT c.ret, p.data, p.truncated FROM call c JOIN syscall_def d ON d.abi = c.abi"
           " AND d.nr = c.nr JOIN payload p ON p.call_id = c.id AND p.dir = 1"
           " WHERE d.name = 'sys_read' AND c.arg2 = 1000 AND c.ret = 1000")
    C.check(f"dd's read of the file has its first {CAP} bytes, truncated",
            rd and rd[0][1] == DATA[:CAP] and rd[0][2] == 1, rd and (len(rd[0][1]), rd[0][2]))
    ws = q("SELECT length(p.data) FROM call c JOIN syscall_def d ON d.abi = c.abi AND d.nr = c.nr"
           " JOIN payload p ON p.call_id = c.id WHERE d.name = 'sys_wait4' AND p.arg = 1")
    C.check("a buffer without a byte count (wait4's status) is read up to cap, not by ret",
            all(w[0] <= CAP for w in ws), ws[:4])

# penguin's readers: the event and syscall views, joined as its ORM joins them
miss = q("SELECT s.retno, s.retno_repr, s.arg0_repr, s.arg1_repr, e.procname FROM syscall s"
         " JOIN event e ON e.id = s.id WHERE s.name LIKE 'sys_%stat%' AND s.retno = -2")
C.check("the syscall view: stat's ENOENT", any(r[1].startswith("ENOENT(") for r in miss), miss[:3])
if opt.payload != "none":
    rep = q("SELECT s.arg0_repr || ' ' || s.arg1_repr, s.procname FROM syscall s"
            " WHERE s.name IN ('sys_open', 'sys_openat') AND (s.arg0_repr LIKE '%sl_data%'"
            " OR s.arg1_repr LIKE '%sl_data%')")
    C.check("the syscall view: open's path in its argument representation",
            any('("/tmp/sl_data")' in r[0] for r in rep), rep[:3])
    if osi:
        C.check("the views name the process (osi)", any(r[1] == "cat" for r in rep), rep[:3])
enomsg = 35 if arch.startswith("mips") else 42
C.check("the errno table has the guest's numbers (ENOMSG)",
        q("SELECT name FROM errno WHERE num = ?", enomsg) == [("ENOMSG",)],
        q("SELECT num FROM errno WHERE name = 'ENOMSG'"))
C.check("nothing dropped", int(meta.get("drops", 1)) == 0, meta.get("drops"))
db.close()
if not opt.db:
    os.unlink(db_path)
    os.rmdir(tmpdir)
sys.exit(C.report(f"SYSCALLS_LOGGER arch={arch} payload={opt.payload} osi={osi} flush={opt.flush}"))
