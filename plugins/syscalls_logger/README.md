Plugin: syscalls_logger
=======================

Summary
-------

Logs every system call of the guest into a SQLite database: one row per call, its entry and its
return paired, with string arguments and (optionally) the first bytes of buffers. The database has
`event` and `syscall` views with the columns of penguin's `Syscall` events, so readers written for
penguin's `plugins.db` read it unchanged.

It is a filtered subscriber of syscalls2's raw tier (`syscalls2_raw_add`; syscalls2 loaded with
`load-info`, which it does itself if nothing has loaded syscalls2 yet) and shares syscalls2 with
its other users. The engine delivers only the calls it logs (`only=`, `exclude=`), and of those
only the returns, plus the entries of the calls that carry strings (with a payload mode that reads
them) or never return. Linux guests whose returns the engine pairs.

How it works
------------

- **vCPU threads** do no SQLite work and no formatting. At a call's return a vCPU appends one
  fixed-size record (the call's argument words as the engine captured them at the entry, its
  return value and the engine's flags) and the payload bytes its payload mode asks for to its own
  buffer, a chunk (`chunk=` bytes) it fills by bumping an offset; at an entry with strings, an
  entry record with them. A full chunk goes to the writer.
- **The writer thread** takes the full chunks, joins a call's entry record to its return by the
  engine's call id, and inserts one `call` row per call through prepared statements, in
  transactions of up to a million rows (`journal_mode=OFF`, `synchronous=OFF`). It also commits
  after 2 s idle.
- **Memory is bounded** (`mem=`): with every chunk in use, a vCPU waits for the writer
  (`on_full=wait`, nothing is lost) or drops the call and counts it (`on_full=drop`; `meta.drops`).
- **Calls without a return.** A noreturn call (exit, exit_group, rt_sigreturn) is written at its
  entry, flagged `NORETURN`. The engine flags an execve that succeeds `ENDED` (written without
  `ret`), and a call the kernel restarts `RESTART` (with the value it returned; the restarted call
  is a new row). A vfork or clone child's first return is a row flagged `CHILD`, and the caller's
  return another. A call with strings still pending at the end (blocked) is written flagged
  `UNPAIRED`, without `ret`; other calls still blocked at the end are not written.
- **Payloads.** String arguments (`SYSCALL_ARG_STR_PTR`; `argv` and `envp` as NUL-separated
  strings) are read at the entry. Buffers (`SYSCALL_ARG_BUF_PTR`) are read at the return, their
  first `min(ret, cap)` bytes (what `read` filled, what `write` took); structs
  (`SYSCALL_ARG_STRUCT_PTR`) after a success, their first `cap` bytes (their size is not in
  syscalls2's tables). A payload cut at `cap` is marked `truncated`.
- **Processes** (osi loaded before it): each call's `proc` is a `process` row (task key, pid,
  name), read from osi once per task and again after an execve. A call's process is the one at
  its entry when an entry record was written, else at its return (an `ENDED` execve's: the new
  program's).

Arguments
---------

* `db`: database path, default `syscalls.db` (replaced if it exists).
* `payload`: `none` (numbers only), `strings` (default), `buffers` (strings and buffers).
* `cap`: bytes kept of each string or buffer, default 256.
* `only`, `exclude`: calls to log, or not to: names (`read` or `sys_read`) or numbers,
  comma-separated.
* `procname`: only the processes of these names (comma-separated), through the engine's process
  filters (needs a process provider: osi_isf).
* `on_full`: `wait` (default) or `drop`.
* `chunk`: bytes per buffer chunk, default 4 MiB. `mem`: most bytes buffered, default 256 MiB.

```python
panda.load_plugin("syscalls2", {"load-info": True})
panda.load_plugin("syscalls_logger", {"db": "calls.db", "payload": "buffers", "cap": 128})
```

Finishing the database
----------------------

Unloading the plugin finishes the database: the buffered calls are written, then the calls left
without a return and the `meta` table, and the file is closed. Without unloading, a client calls
`syscalls_logger_flush()` (`syscalls_logger_int_fns.h`) while the guest is stopped, for example
once `run()` has returned:

```python
panda.run()
panda.plugins["syscalls_logger"].syscalls_logger_flush()   # True; False if already finished
```

After it the plugin logs nothing more, and unloading it later only frees it.

The database
------------

| table | rows |
|---|---|
| `meta(key, value)` | arch, version, payload mode, cap, counts (rows, drops, waits, unpaired, restarts and ends, the engine's evictions) |
| `syscall_def(abi, nr, name, nargs, noreturn, argN_name, argN_kind, argN_type)` | each call seen, from syscalls2's tables; `abi` is syscalls2's profile (a 32-bit task on x86_64 has i386's) |
| `call(id, cid, vcpu, abi, nr, pc, task, arg0..arg5, ret, flags, proc)` | one per call, in the order the writer paired them; `cid` is the engine's call id (entry order); `task` the engine's task key (`PandaSyscallCall.key`; 0 for a call the engine does not keep); `flags` the engine's delivery flags (`RETURN` 1, `ERROR` 4, `MOVED` 8, `CHILD` 16, `ENDED` 32, `RESTART` 2) and `NORETURN` 256, `UNPAIRED` 512 |
| `payload(call_id, arg, dir, data, truncated)` | `dir` 0: read at the entry, 1: at the return |
| `process(id, task, pid, name)` | with osi |
| `errno(num, name, desc)` | the guest's errno numbers, from Linux's uapi headers: the generic ones, MIPS's or PowerPC's (`errno_linux.h`, made by `gen_errno.py`) |

Values are stored raw (64-bit, two's complement): the argument words as the engine captured them
(a 64-bit argument of a 32-bit ABI spans two). On MIPS o32 the fifth and sixth words are on the
user stack, which the engine does not capture: `arg4` and `arg5` are NULL there. A number beyond
syscalls2's tables is logged at its return only. The views make the text: `syscall(id, name,
retno, retno_repr, arg0..arg5, arg0_repr..arg5_repr, procname)` and `event(id, type, procname,
proc_id)`. A vfork or clone child's first return is a row of its own, flagged `CHILD`.
