# The Python API

pandare2 runs the engine inside your Python process. This page explains how a pandare2 program
is put together: the `Panda` object, where your code runs, driving the guest, reading its memory
and registers, and callbacks. The [Python API reference](../reference/python.md) has every method.

## Startup capabilities

A startup capability is something a run must choose before the machine exists. There are two,
and none is chosen by default:

- `record`: the run may record. It launches a recordable machine (one TCG vCPU thread, one vCPU,
  virtio kicks as MMIO exits, the disk behind blkreplay); without it, `record` raises.
- `taint`: taint's shadow state is reserved before guest memory exists. Taint runs in a replay.

Choose them with `capabilities=` (a list, or a comma-separated string):
`Panda(generic=image, capabilities=["record"])`. Both need TCG. Everything else (callbacks,
plugins, hooks, guest hypercalls, fast snapshots, loading a snapshot taken under another
accelerator or clock) needs no capability. A replay needs none either: `run_replay` launches the
recording's machine itself.

From C, `panda_configure_capabilities(PANDA_CAP_RECORD | PANDA_CAP_TAINT)` before `panda_init`;
on the command line, `-capabilities record,taint`.

## The Panda object

A `Panda` object owns one engine instance. An engine initializes QEMU once per process and can't
be reset, so a process has at most one `Panda` per architecture, for its whole life: a second
one of the same architecture, even after the first one's `run()` has ended, raises
`pandare2.EngineInUseError`. Programs that need several runs, such as a recording and its
replays, start a child process for each (`tests/rr.py` does).

`Panda`s of different architectures can share a process, and run one after the other from any
thread, but not at the same time: the engines share GLib's main context, so a `run()` while
another `Panda` in the process runs raises `EngineInUseError` too. `tests/multi.py` shows each
case. Run instances in parallel in separate processes.

Most programs start from an image built by `pandare2.mkimage` ([Getting started](getting-started.md)):

```python
--8<-- "tests/osi_isf.py:setup"
```

`generic=` takes the image: the path of its `.json`, of a `.yaml` or `.yml` with the same keys,
or a dict of them. The image is the base: the architecture, memory size, disk, serial-console
prompt, OS and machine arguments come from it, and a keyword you pass wins over the image's value
(`mem=`, `qcow=`, `expect_prompt=`, `os_version=`). `extra_args=` go after the image's, so a later
`-cpu` takes effect. An `arch=` that differs from the image's raises `ValueError`: the disk can't
boot as another architecture. A `mem=` that differs from the size the image's snapshots were
taken with makes `revert_sync` raise, naming both sizes. The image's kernel symbols go to the OSI
plugins: `load_plugin("osi_isf")` and `load_plugin("osi_linux")` get them without arguments
(`panda.isf`, `panda.kconf_file`).

Without an image, name the architecture and pass the machine yourself, as `tests/smoke.py` does
on the [overview](../index.md) page: `Panda(arch=..., mem=..., extra_args=[...])`.

The arguments you will use most:

| argument | what it does |
|---|---|
| `generic` | an image from `pandare2.mkimage` (`.json`, `.yaml` or a dict): the base the other arguments override |
| `arch`, `mem` | the target and RAM size (default `"i386"` and `"128M"`, or the image's) |
| `extra_args` | more engine arguments, a list or a string (`["-icount", "shift=6,sleep=off"]`), after the image's |
| `accel` | `"tcg"` (default) or `"kvm"` ([KVM](kvm.md)); checked when the `Panda` is made |
| `host_args` | the whole QEMU command line, for a host program that builds it ([below](#a-host-with-its-own-command-line)) |
| `rr` | make the VM recordable ([Record and replay](record-replay.md)); pass it to replays too |
| `monitor` | `"qmp"` (default), `"hmp"` or `None`: the monitor `run_monitor_cmd` uses |
| `machine`, `modules` | a `MachineBuilder` machine or panda modules ([Machines](machines.md)) |
| `plugin_path`, `libpanda_path`, `biospath` | where the plugins, the engine and the firmware are (also `$PANDA_PLUGIN_DIR`, `$PANDA_LIB`); the defaults are the wheel's or the flake's |
| `catch_exceptions` | default `True`: an exception in a callback ends the run and `run()` raises it |

The arguments after `qcow` are keyword-only. Making a `Panda` loads the engine library and builds
QEMU's command line (`panda.panda_args`); it starts no thread and prints nothing. Messages go to
the `pandare2` logger (`logging.getLogger("pandare2")`): the command line at `INFO`, problems at
`WARNING`. The serial console and the monitor are sockets connected to your process, so `$TMPDIR`
holds nothing of pandare2's.

`panda.arch_name` is the target, `panda.arch` has the register helpers, and `panda.libpanda` is
the engine's C API through cffi (`panda.ffi`), for what has no Python wrapper yet.

### A host with its own command line

A program that already builds QEMU's command line, such as a firmware rehosting tool, passes it as
`host_args=`, a list of the arguments after `argv[0]`:

```python
panda = Panda(arch="x86_64", host_args=["-M", "pc", "-m", "1G", "-kernel", kernel, "-display", "none",
                                        "-qmp", "unix:/run/vm/qmp.sock,server=on,wait=off"])
panda.panda_args += ["-L", panda.biospath]      # the engine's firmware directory
```

pandare2 uses the arguments as given and adds only what loads its plugin interface (and
`-capabilities`, for `capabilities=`). So:

- there is no `-L`, `-m` or `-display` that you don't pass (without a display option, QEMU opens a
  VNC server on localhost), and no serial console or monitor of pandare2's: `run_serial_cmd` and
  `run_monitor_cmd` don't work;
- the arguments that describe a machine or a console (`generic`, `mem`, `qcow`, `machine`,
  `modules`, `extra_args`, `biospath`, `expect_prompt`, `serial_kwargs`, `monitor`) raise
  `ValueError` next to it;
- `panda.panda_args` can change until `run()`. The accelerator is the one the arguments select. If
  they come after the constructor (`host_args=[]`), say `accel="kvm"` there; `run()` raises
  `ValueError` if they then select another;
- to record, pass `capabilities=["record"]` and a recordable machine's arguments (disks behind
  `blkreplay`); `run_replay` uses the arguments as they are.

Callbacks, plugins, hooks and the rest work as on any `Panda`.

[`@panda.hypercall`](kvm.md#hypercalls) answers the guest's hypercalls, under TCG and KVM. The rest of
the engine's embedding API (`system/panda-embed.h`, which documents each function) is in
`panda.libpanda`, with its callback types in `panda.ffi`:

| | |
|---|---|
| `panda_read_guest_reg`, `panda_write_guest_reg` | registers by GDB number, as bytes in target order; from a callback on the vCPU's thread |
| `panda_schedule_snapshot(name, load)` | save or load an internal snapshot from the main loop; from any thread |
| `panda_save_snapshot`, `panda_load_snapshot` | the same now, returning whether it worked; only from a `queue_main_loop_wait_fn` function |
| `panda_qmp_emit_event(name, json)` | send an event to every QMP client; from any thread |
| `panda_set_qmp_callback` | answer the QMP commands QEMU doesn't know |
| `panda_add_mmio_region` | answer the guest's accesses to a physical address range; from `cb_after_machine_init` on |
| `panda_set_guest_hypercall_callback`, `panda_register_guest_hypercall` | one function for all the registered hypercall numbers, for a host with its own dispatcher; it is asked before `@panda.hypercall` handlers |

These are plain C calls: strings are `bytes`, the engine must have started (`panda.run()`) for all but
the callback setters and `panda_register_guest_hypercall`, and you keep a callback object alive for as
long as the engine can call it. An exception in one is cffi's to handle: it is printed, the engine gets
the callback's `error=` value (default 0) and the run goes on. Pass `onerror=` to do something else.

```python
ffi, lib = panda.ffi, panda.libpanda

@ffi.callback("panda_qmp_cb_t")
def on_command(command, args, result, opaque):
    if ffi.string(command) != b"my-status":
        return False                                    # not ours: QEMU answers CommandNotFound
    result[0] = lib.strdup(b'{"ready": true}')          # malloc'd: the engine frees it
    return True
lib.panda_set_qmp_callback(on_command, ffi.NULL)

@panda.hypercall(0x1338)
def on_ready(cpu):
    lib.panda_qmp_emit_event(b"GUEST_READY", b'{"n": 1}')
```

`tests/embed_panda.py` uses all of it.

## run() and where your code runs

`panda.run()` starts the guest and returns when the analysis ends: you call `end_analysis()`, the
guest shuts down, or a replay reaches its end. On the way out it unloads the plugins and deletes
the callbacks.

While it runs, your code runs in one of three places:

| | runs on | the guest | use it for |
|---|---|---|---|
| callbacks (`@panda.cb_*`, `@panda.ppp`, `@panda.hypercall`, `@panda.hook`) | the vCPU thread | stopped until you return | reading and writing guest state, turning callbacks on and off |
| blocking functions (`@panda.queue_blocking`) | a thread of their own | running | driving the guest: `run_serial_cmd`, `revert_sync`, `run_monitor_cmd`, `record_cmd` |
| main-loop functions (`panda.queue_main_loop_wait_fn(fn, args)`) | QEMU's main loop | between vCPU runs | snapshot loads and saves, fast restore, anything that needs the VM stopped |

Blocking functions wait for the guest, so never call one from a callback: the guest can't run
until the callback returns. A callback that needs a blocking step queues it instead, as the fuzz
loop in [Snapshots](snapshots.md) does with `vm_stop`, `queue_main_loop_wait_fn` and
`panda_cont`.

Blocking functions run in the order they were queued. This one, from `tests/hookalias.py`, sets
up two guest processes, reads their state over the console, registers a hook at an address it
learned from the guest, and lets the processes run into it:

```python
--8<-- "tests/hookalias.py:drive"
```

`end_analysis()` stops the run from any thread. `stop_run()` stops it without unloading plugins
first.

Before `run()`, load plugins and register callbacks. The methods that act on the running VM
(`vm_stop`, `cont`, `snap`, `reset`, `revert_async`, `record`, the memory reads and writes,
`run_monitor_cmd` and the blocking helpers built on it) need the engine, which starts in `run()`:
called before it they raise `RuntimeError`, as `cont` and `run_monitor_cmd` do after `run()` has
returned.

## Driving the guest

These need a guest with a shell on its serial console and a prompt pandare2 knows, which the
mkimage images have. Call them from a blocking function.

- `run_serial_cmd(cmd, timeout=None)` types a command, waits for the next prompt, and returns
  what the command printed. The default timeout is 30 seconds.
- `revert_sync(name)` loads a snapshot (`loadvm`) and returns once it has loaded. It raises
  `ValueError` if the image has no such snapshot, `RuntimeError` if the snapshot's RAM size isn't
  the machine's (`mem=`), and returns QEMU's message on other errors.
- `run_monitor_cmd(cmd)` runs an HMP monitor command (`savevm`, `info snapshots`, ...) and
  returns its output. With `monitor="qmp"` (the default) it goes through QMP's
  `human-monitor-command`; with `monitor=None` it raises `RuntimeError`.

## Memory and registers

Inside a callback the vCPU is stopped, so guest memory and registers are consistent. This is
`tests/api.py`, in its hypercall callback, reading and writing a buffer its guest program passed
in (`marker`), and a kernel symbol's address (`banner_addr`):

```python
--8<-- "tests/api.py:memory"
```

- `virtual_memory_read(cpu, addr, length)` and `virtual_memory_write(cpu, addr, data)` go through
  the guest's page tables; `fmt="int"` returns an integer instead of bytes. They raise
  `ValueError` when the address isn't mapped.
- On MIPS the guest's kernel refills the TLB in software, and the page tables are its own
  structure: the only walker the architecture defines (the optional hardware page walker,
  CP0 PWCtl) is on no CPU model a consumer runs, and not at all on 64-bit. So a read of a mapped
  address (kuseg, kseg2/3, xuseg, xkseg) sees only the pages the TLB holds; the unmapped segments
  (kseg0, kseg1, xkphys) always translate. A user page the task has but the TLB doesn't hold
  raises `ValueError`. Read such a page where the guest has just used it (at the return of the
  system call that copied it), through an injection session (`ctx.read` pages it in, below), or
  walk the process's page tables yourself from the kernel's structures (OSI).
- `physical_memory_read(addr, length)` and `physical_memory_write(addr, data)` take guest
  physical addresses; `virt_to_phys(cpu, addr)` translates one.
- `read_str(cpu, addr)` reads a C string.

### System calls injected into a task

`panda.inject` has a task make system calls for you, and then go on as if nothing happened. A
generator chooses the calls one at a time; each `yield syscall(...)` is one call, and evaluates to
its value (a negative `errno` on failure):

```python
from pandare2.inject import syscall

def hostname(ctx):
    pid = yield syscall("getpid")
    buf = yield from ctx.alloc(4096)                # anonymous memory, present, unmapped at the end
    yield from ctx.write(buf, b"/etc/hostname\0")
    fd = yield syscall("openat", -100, buf, 0, check=True)   # check: raise InjectFailed
    n = yield syscall("read", fd, buf + 256, 200)
    name = yield from ctx.read(buf + 256, n)
    yield syscall("close", fd)
    return pid, name

s = panda.inject(hostname, asid=asid)       # from any callback, the main loop or a thread
s.done(lambda result, error: print(result, error))
```

The approach follows HyDE (Fasano et al., ACSAC '24).

Arguments that point at memory can be buffers instead: `In(data)` (a `str` gets a NUL) is copied
into a scratch area the session maps in the task before the call, `Out(size)` is zeroed before
it and holds the bytes after it (`.data`), and `InOut(data)` does both. `ctx.read_file(path)` and
`ctx.write_file(path, data)` are built on them:

```python
from pandare2.inject import syscall, In, Out

def hostname(ctx):
    fd = yield syscall("openat", -100, In("/etc/hostname"), 0, check=True)
    n = yield syscall("read", fd, buf := Out(256), 256)
    yield syscall("close", fd)
    return buf.data[:n]             # or: return (yield from ctx.read_file("/etc/hostname"))
```

`panda.inject.coopt(match, gen)` borrows the next task whose system-call entry matches (a call
name, a number, a list of them, or `None` for any call; `predicate=f(cpu, callno)` narrows it)
and runs `gen` in that thread once the matched call is back. Raising `Decline` in the generator
gives the task back and waits for another one (not one that declined): HyDE's programs check
`geteuid()` first this way. It returns a `Coopt` with `done(cb)`, `result(timeout)`, `cancel()`
and `session`. It uses syscalls2's `on_all_sys_enter` (and loads syscalls2 if it isn't loaded)
while a coopt is pending, and unsubscribes when none is. `python/examples/inject_ps.py` and
`inject_pwreset.py` are HyDE's process lister and password reset on it.

`coopt(..., before_syscall=True)` holds the task at the matched call's entry: the call does not
enter the kernel yet, and the generator runs first. `ctx.call` is the held call (`nr`, `name`,
`args`). When the generator ends the call goes on as it was, with the arguments set by
`ctx.set_arg(i, value)`, or not at all after `ctx.skip(value)` (the task continues after its
system-call instruction with that value; -errno for an error). HyDE's "finish with the task's own
call" is `ret = yield ctx.original()` then `ctx.skip(ret)`. A generator that fails, a timeout or
a cancel resumes the call as it was. The default (`before_syscall=None`) holds for `match=None`
or a function (any call: an after-call session would wait for a task about to block), and runs
after the call for named calls, where a task that blocks in its call longer than the session's
`timeout` is let go and the next match tried.

From a syscalls2 entry callback, `panda.inject.hold(gen, cpu)` holds that call the same way,
and `panda.inject.skip(cpu, value)` and `panda.inject.set_args(cpu, {index: value})` are the
policies that need no injected call. The held call, made after its hold, is delivered to the
entry callbacks again (and again if the kernel restarts it): there
`panda.inject.entry_resumed()` is True, and coopt does not hold it. A signal during the hold runs
its handler first, and the session then runs when the task is back at its call. Only
system-call instructions the engine translates are held: AArch32 SVC and x86 `INT 0x80` entries
are refused (`InjectRefused`). `tests/inject_hold.py` runs HyDE's no_root_socks, untrusted_root
and file_access_log on it.

Where the calls run:

- `asid=` (or `cpu=`, its current address space): the next time any thread of the process runs
  in user mode. `task=` targets one thread by the engine's task key (syscalls2 declares it). On
  a MIPS or LoongArch machine with several CPUs, ASIDs are per CPU, so `asid=` is refused there:
  use `task=`. On MIPS and LoongArch the kernel also gives a running process a new ASID when it
  flushes a large range of it (an `munmap` can) and at rollover, so an `asid=` session can time
  out: use `task=` there.

Between calls the generator runs on the vCPU's thread with the task current. `ctx.read` and
`ctx.write` use the task's memory (a write never reaches a read-only or shared copy-on-write
page: `panda.guest.write_virt_user`). A page the task doesn't have present (never touched,
dropped, or for a write, copy-on-write) is paged in by a call the task makes, and the access is
retried; nothing is called unless an access faults. That call is `madvise(MADV_POPULATE_READ)` or
`MADV_POPULATE_WRITE` (Linux 5.14+, over the rest of the access at once). Before 5.14, or with
`panda.inject.page_in = "fallback"`, a read uses `faccessat` on the page (the kernel reads a path
from it; nothing changes), and a write uses `futex(FUTEX_WAKE_OP)` adding 0 to the page's first
word: atomic, through a write fault, contents unchanged, and with an unknown comparison it ends
before any waiter is woken. A `ctx.alloc` range of the session's own also falls back to
`getrandom` over the bytes about to be written. The kernel's support is found out once per ABI
(an empty `madvise` tells unknown advice from a refused range), and so is the page size when it
isn't 4 KiB (16 KiB on LoongArch, 64 KiB on many PowerPC and some arm64 kernels): a `madvise`
refused for an unaligned start is followed by empty `madvise` calls at 4 KiB, 8 KiB, ... until
one is aligned, and the page-in, its range and the access's pieces use that size from then on
(`ctx.page_size`). What the task can't access (no mapping, a read-only page for a write) still
raises `InjectFailed` with errno 14 (EFAULT), and a read-only or shared copy-on-write page is
never written. `panda.inject.page_in = None` turns page-in off; `session.page_ins` lists the
pages paged in. This works the same in ordinary sessions, `coopt` and holds, and for `In`/`Out`
buffers and `ctx.read_file`/`ctx.write_file`.
Where the guest's kernel refills the TLB itself (MIPS, LoongArch, PowerPC), a page the debug walk
still misses (or one of a `ctx.alloc` range) is first accessed by the task itself. Call numbers
come from the task's ABI (`ctx.abi`: `"x86_64"`, `"i386"`, `"aarch64"`, `"arm"`, `"riscv64"`,
`"riscv32"`, `"mips_o32"`, `"mips_n64"`, `"ppc"`, `"ppc64"`, `"loongarch64"`); give a number instead of a name
for a call the table lacks. `ctx.bits` and `ctx.byteorder` (`"little"` or `"big"`: a little-endian
PowerPC guest's is little) give the task's structure layout. Names are the kernel's: on the 32-bit ABIs a call with a 64-bit time
variant has it under the plain name, so `syscall("clock_nanosleep")` is the time64 call there
(64-bit `struct timespec`), and the old one is `"clock_nanosleep_time32"`; `nanosleep`, which has
no time64 variant, is under its plain name everywhere but riscv32, whose kernel has only the
time64 calls (sleep with `clock_nanosleep` there). `s.result(timeout)` waits for the generator's return value from a
`queue_blocking` function or another thread of yours; inside a callback use `done`.

Errors are `InjectError`s: `InjectRefused` (during record/replay, under KVM, a target or task
without an injector; a `fork`, `vfork`, `clone` or `clone3`, whose child would come back with the
injected registers; an `exit`, `exit_group`, `execve`, `execveat`, `sigreturn` or `rt_sigreturn`,
which never return to the call, unless `replace=True` (below): the engine refuses these by
number however the number is encoded, for C callers too), `InjectTimeout` (5 s of guest time by default), `InjectCancelled`
(a snapshot was loaded first, or `s.cancel()`: a session whose thread is inside a call ends once
the thread is back with its registers), `InjectAbandoned` (the thread left the call another way:
a signal handler that `longjmp`s, an rseq abort). A thread killed inside an injected call never
comes back: its saved registers are dropped 30 s of guest time after its session ended
(`panda.inject.stats()["leaked"]`), so give a session whose calls block longer than that a longer
timeout. The guest sees system calls its program didn't make (seccomp, `strace` and audit see them
too). Not saved: SVE state above the 128-bit V registers on AArch64 and the RISC-V vector
registers, which a system call discards. Starting a recording is refused while a task is inside
an injected call or a session is choosing its call, and `panda.inject` during record/replay
raises `InjectRefused` ("record/replay is active or starting").

#### Replacing the task's continuation

`exit`, `exit_group`, `execve` and `execveat` can be injected only with `replace=True`. **This
changes the guest's execution flow**: the call replaces what the task was doing, and its saved
registers are thrown away instead of put back.

```python
def run_instead(ctx):
    buf = yield from ctx.alloc(4096)
    yield from ctx.write(buf, b"/bin/true\0")
    err = yield syscall("execve", buf, 0, 0, replace=True)
    return err                              # only if the execve failed

s = panda.inject(run_instead, task=key)     # s.replaced: "execed" or "exited", or None
```

- `exit` and `exit_group`: the session ends as the call goes out, with `s.replaced == "exited"`;
  the thread (or, for `exit_group`, the process) is gone, and the generator is closed. After
  `exit_group`, sessions still queued for that address space end `InjectCancelled` (not on MIPS
  and LoongArch).
- `execve` and `execveat` that succeed: the session ends when the task is first seen in user
  mode in its new image, with `s.replaced == "execed"`, and the generator is closed. The old
  image's other threads inside injected calls are dropped, and sessions queued for its address
  space end `InjectCancelled` (not on MIPS and LoongArch). The task is recognized by its task key,
  so `execve` with `replace=True` needs syscalls2 with a task locator; without one it is refused.
- An `execve` that fails returns to the generator like any call (a negative `errno`, or
  `InjectFailed` with `check=True`); the session goes on and puts the registers back at its end.
- `sigreturn` and `rt_sigreturn` are refused even with `replace=True`: they load every register
  from a signal frame at the task's own stack pointer, where there is none. Set the registers
  yourself instead. `replace=True` on any other call is refused too.

`ctx.alloc` ranges are not unmapped after a replacement (the image goes with them; after a plain
`exit` of one thread of several, `ctx.free` them first). Record/replay rules are the same as for
any session. From C: next() answers `PANDA_INJECT_REPLACE`, and done() gets
`PANDA_INJECT_EXITED` or `PANDA_INJECT_EXECED` (`panda/inject.h`).

Registers are in `panda.arch`: `get_reg(cpu, name)` and `set_reg(cpu, name, value)`, `get_pc`
and `set_pc`, and `get_arg(cpu, n, convention=...)`, which reads the n-th argument of a call
(`"syscall"` for system calls and hypercalls, `"linux_kernel"` at a Linux kernel function's
first instruction). `"linux_kernel"` is the engine's table (`panda_kernel_func_arg`), on every
architecture, and `kernel_func_arg_loc(cpu, n)` says where the argument is: a register (the name
`get_reg` takes) or a stack offset. `cpu_env(cpu)` is the whole CPU state, for
registers without a name. This bare-metal test sets the pc before the CPU starts, and reads a
hypercall's argument:

```python
--8<-- "tests/machine_sw.py:setup"
```

```python
--8<-- "tests/machine_sw.py:hypercall"
```

In a callback in the middle of a block, `get_pc` returns the block's start, not the current
instruction's address. `enable_precise_pc()` doesn't change that yet (`tests/api.py` lists it
as a known gap).

## Callbacks

Every PANDA callback has a decorator, `@panda.cb_<name>`; the
[callback reference](../reference/callbacks.md) lists them, with their arguments and whether
each fires in this engine. The decorator of one that doesn't fire raises `NotImplementedError`
(`pandare2.callbacks` has the lists). A decorator registers the function and returns a
`Callback` handle, which calls the function when called. `panda.cb_<name>(fn, name=..., ...)`
registers `fn` the same way. Most callbacks need TCG: under `accel="kvm"` only `main_loop_wait`,
`after_machine_init`, `after_loadvm`, `guest_hypercall` and `after_guest_hypercall` fire, and the other
decorators raise `NotImplementedError`.

Use `start_block_exec(cpu, tb)` for block entry and `end_block_exec(cpu, tb)` for
normal completion. The end callback runs after guest operations and the outgoing PC update,
before transferring to another block or returning to the dispatcher. Faults, exceptions and
other early exits do not produce an end event. The older `before_block_exec` and
`after_block_exec` names remain compatibility spellings; the latter receives exit code zero.

Block instrumentation follows registration, once per kind: the first registration of an entry-kind
block callback (`start_block_exec`, `before_block_exec`, `before_block_exec_invalidate_opt`; enabled
or not) instruments every block's entry, the first of an end-kind one (`end_block_exec`,
`after_block_exec`) every block's end, and each flushes translated code once (so registering
`before_block_exec` and later `after_block_exec` retranslates twice; blocks that record/replay cuts
always get both). It stays for the rest of the run, also after the last block callback is
unregistered (`delete_callback`, plugin unload), so registering one again later costs nothing.
Enabling and disabling (`enable_callback`, `disable_callback`, a process filter at each switch
into or out of the process; see the process filters in snapshots.md), and registering and
unregistering after the first time, only set a gate that each block tests before calling out, so
they cost no retranslation. From then on every block pays the gate of each instrumented kind (a load, a test and a
branch each) and, on x86_64 and aarch64, the address store below, whether any block callback is still registered or not. Activation does not report past block
entries or completions; an end callback enabled while a block runs (from a callback or hypercall
in it) sees that block's end without its entry. In a run that never registers a block callback,
blocks carry neither a helper nor a gate. QEMU's translator emits block instrumentation itself, so
block callbacks never need QEMU's plugin translation path. Until an instruction or memory
callback, `block_translate` or coverage is registered, QEMU
translates as it does without plugins: no plugin pass over each block, and no extra store per
guest load or store. The first such registration switches every vCPU to QEMU's plugin translation
path for the rest of the run. Block callbacks don't tie a block to one virtual
address: on targets with PC-relative translation (x86_64, aarch64) code mapped into several
address spaces stays translated once, and each block stores the address it runs at when it
starts, so `panda.tb_pc(cpu, tb)` in an end callback is the block's address, not the PC it moved
on to (`tb.pc` is 0 for such a block). Changing control flow requires the engine's explicit PC-set
and exit API (`qemu_plugin_set_pc`); assigning the raw PC alone does not redirect a chained edge.

An exception in a callback can't propagate into the engine: with `catch_exceptions` (the default)
pandare2 keeps it, ends the analysis and `run()` raises it; until then the callbacks return
without calling your functions.

A callback has a name (the function's, or `name=`) and can start disabled. `insn_exec` runs only
for instructions whose `insn_translate` returned true, so this pair, from `tests/blocks.py`,
instruments only the test program's code:

```python
--8<-- "tests/blocks.py:insn"
```

`panda.enable_callback("it")` and `panda.disable_callback("it")` turn one on and off by name, from
any thread, including from inside another callback. `delete_callback(name)` removes it. The
handle does the same without the name: `it.enable()`, `it.disable()`, `it.delete()`, and
`it.proc_filter` for a process filter (see [process filters](snapshots.md#process-filters); a
filter can be added before osi_isf loads, and pandare2 loads osi_isf itself for a Linux image that
has an ISF). `it.status` says whether the callback runs, and if not, why: `print(it.status)` gives
for example `callback before_block_exec 'it': pending [provider_pairing, osi_isf]: osi_isf has not
paired with the running kernel yet`, and `panda.proc_status()` lists the record of the process
provider, every process filter and every filtered callback and hook (see
[is it active](snapshots.md#is-it-active-and-if-not-why)).
Registering a name again replaces the earlier callback, so callbacks registered in a loop need
their own `name=`:

```python
handles = [panda.cb_before_block_exec(count, name=f"count{n}", proc_filter=fid[n])
           for n in range(len(fid))]
```

A decorator is a function, so callbacks can also be registered while the guest runs. Here
(`tests/late.py`) a hypercall from the guest registers instruction and memory callbacks on code
that was already translated, and deletes them at the next hypercall; they still see that code
run:

```python
--8<-- "tests/late.py:late"
```

Some callbacks return a value that changes what the guest does (`insn_translate` returns whether
to instrument, `before_handle_exception` the exception to raise); the reference gives each
signature.

The other kinds of callback:

- `@panda.ppp(plugin, name)` registers with a C plugin's callback, such as syscalls2's
  `on_sys_openat_enter` or osi's `on_task_change`. See [Plugins](plugins.md).
- `@panda.hypercall(magic)` runs when the guest executes the hypercall instruction with that
  magic number as its first system-call argument (through the hypercaller plugin); read the rest
  with `panda.arch.get_arg(cpu, n, convention="syscall")`. It works under TCG and
  [KVM](kvm.md#hypercalls).
- `@panda.hook(addr, kernel=False)` runs when the guest starts a block at `addr` (through the
  hooks plugin). It returns a `Hook` handle shaped like a callback's: `enable()`, `disable()`,
  `delete()`, and `proc_filter`, which `proc_filter=`, `procname=` and `pid=` set when it is added.

Memory callbacks (`virt_mem_after_read` and the rest) work once registered. A registered memory
callback instruments every load or store even while it is disabled, so register them when you
need them, as `tests/late.py` does. `enable_memcb()` and `disable_memcb()` are accepted but have
no effect in this engine.

Memory callbacks see device (MMIO) accesses too: a `phys_mem_*` callback gets the device
register's guest physical address. `mmio_after_read` and `mmio_before_write` fire only for those,
after a load from a device and before a store to one; `tests/mmio.py` checks them on a real
device register. Their `val` is a copy: unlike classic PANDA, setting `val[0]` changes neither
what the guest loads nor what the device receives. Reading a device's address back from a
callback doesn't reach the device: PANDA's readers fail on device memory, and
`physical_memory_read` and `virtual_memory_read` currently miss that failure and return zero bytes.
(QEMU's own readers, such as `address_space_read`, would perform a device access, side effects
included.)

## Debugging: panda.dbg

`panda.dbg` is experimental: its API may change.

`panda.dbg` stops the VM, inspects it and resumes it from Python, in the same process: a
register read costs about a microsecond, where a gdb round trip costs hundreds. The stop is
QEMU's debug stop (every vCPU paused, the virtual clock held), so a gdb attached with `-gdb`
sees it as an ordinary stop. Nothing is registered until `panda.dbg` is first used.

```python
dbg = panda.dbg
bp = dbg.breakpoint(addr, cond=lambda cpu: panda.arch.get_reg(cpu, "RDI") == 3, kernel=True)

@panda.queue_blocking
def session():
    stop = dbg.wait()                   # Stop(cpu, pc, reason, others)
    dbg.context()                       # print the registers, the code and the stack
    print(dbg.regs(), dbg.read(stop.pc, 16), dbg.disas(n=4))
    dbg.step(3)                         # only stop.cpu runs
    bp.delete()
    dbg.cont()
```

- `breakpoint(addr, cond=None, **filters)` takes `panda.hook`'s filters (`kernel`, `asid`,
  `procname`, `pid`); `cond(cpu)` is plain Python, run at each hit. A step (`step`, `next`,
  `finish`) that arrives at a breakpoint is a hit too: the stop is the breakpoint's, `hits` counts
  it, `step(n)` ends there, and the next step or `cont()` leaves without a second report. A
  breakpoint that is made where a vCPU has already stopped is reported when that vCPU goes on.
- `stop(cpu, reason)` from any vCPU callback. In an address hook the vCPU stops before the hooked
  instruction, and the site's callbacks do not run again when it resumes; from a system call's
  entry callback (syscalls2) it stops at the kernel's entry point; from any other callback
  (system call returns, memory callbacks) when it leaves the block it is executing. The other
  vCPUs stop where they are. `Stop.cpu` is the vCPU that asked; others that asked for the same
  stop are in `Stop.others`.
- `Stop.kind` is a `pandare2.dbg.StopKind` (`BREAKPOINT`, `CALLBACK`, `STEP`, `INTERRUPT`,
  `EXTERNAL`); `Stop.breakpoints` has every breakpoint that hit, `Stop.hit_ids` their ids. A
  breakpoint's `id` is the number the shorthand uses; `dbg.breakpoints` lists them.
  `Stop.callbacks` has the reasons that callbacks gave `stop()`, `Stop.threads` the Python threads
  whose step or `interrupt()` made the stop.
- `interrupt()` stops the VM from another thread (`reason` is `"interrupt"`); `Stop.cpu` is a vCPU
  that was not idle, if there is one. It also ends a `step(n)`, `next()` or `finish()` that
  another thread is in.
- `next()` steps over: one instruction and all that it enters (a call, a system call, a page
  fault, the wait for an interrupt), to a stop at the next instruction in the same guest thread
  with the same stack pointer. It follows the thread to another vCPU, which `Stop.cpu` then is;
  other threads and processes, a vfork's child and recursion do not end it. `finish()` steps out: it
  runs the function's own instructions one at a time and steps over what they enter, until its return
  instruction, so it needs no symbols or frame pointers, but a long loop in the function is slow.
  Every vCPU runs while something is stepped over. A call that does not come back (`longjmp`,
  `exit`) ends neither: a breakpoint, `interrupt()` or `timeout=` does. They work on x86_64, i386,
  aarch64 and arm, under TCG (`can_step_over`).
- `wait(timeout)`, `step(n, cpu=None)`, `next()`, `finish()` and `cont()` block: call them from a thread of their own
  (`queue_blocking`, the REPL), never from a callback. `step` runs one vCPU with interrupts and
  timers held; `cont` first steps each vCPU stopped at a hook site over it, as gdb does. An idle
  vCPU is halted until an interrupt, so stepping it raises `TimeoutError`, with the VM stopped.
- `listen(stopped=fn, continued=fn)` calls `fn(stop)` at each stop and `fn(cpu)` when the VM leaves
  one (`cpu` is None when every vCPU runs). Any number of listeners can be added; they run in
  order on a thread of their own, where they can also read, step and continue. `.remove()` ends
  one.
- `regs()`, `reg(name)`, `pc()`, `read(addr, n)`, `write(addr, data)`, `proc()` (osi's process
  name) and `disas(addr=None, n=5)` (capstone) read the reported vCPU, or the one given as `cpu=`.
- `cpus()` lists the vCPUs. `reg_groups()` has the registers in groups, with their sizes and the
  pc and flags. `insns(addr, n, before=0)` is `disas` as `Insn(addr, raw, text)`, also for the
  instructions before an address. Both disassemble in the vCPU's mode: Arm or Thumb, AArch32 in
  an aarch64 guest, 16-, 32- or 64-bit x86; `thumb=` or an odd address picks Thumb.
- `repl()` opens a Python prompt (IPython when installed) at the stop with `dbg`, `panda`, `cpu`
  and `stop` in scope. It also takes gdb-style shorthand, the same commands as `dbg.cmd(line)`:
  `b ADDR`, `d N`, `delete`, `info b`, `c`, `si [N]`, `ni [N]`, `finish`, `x/NFU ADDR` (formats `x d u o t a c s i`,
  sizes `b h w g`), `info r [REG...]`, `p EXPR`, `disas [ADDR [N]]`, `ctx [SECTION...]`;
  and with [symbols](#symbols-backtraces-and-source-lines) `bt [N]`, `list [NAME|FILE:LINE|#FRAME]`,
  `info sym ADDR` and `info files`; an `ADDR` can be a symbol's name then.
  Addresses and expressions are Python, with `$pc`, `$sp` and `$<register>` for register values.
  A line that is one of these runs as the command, any other line as Python (write `(c)` to see
  a Python variable named `c`). Each stop is shown with the context view; `ctx off` ends that.

`context()` prints where the VM is stopped:

```text
vCPU 0 of 1 stopped at 0xffffffff84345da2: step
process dd (pid 68)
--- registers ------------------------------------------------------------------
*RAX 0x0000000000000000  RCX 0x0000000000000000 *RDX 0x0000000000000001
 RBX 0xffff980a8097ff58 *RSP 0xffff980a8097fee0  RBP 0xffff980a8097ff48
*RSI 0x00007f76b7515040 *RDI 0x0000000000000000  R8  0x0000000000000000
 R9  0x0000000000000000  R10 0x0000000000000000  R11 0x0000000000000000
 R12 0x0000000000000000  R13 0x0000000000000000  R14 0x0000000000000000
 R15 0x0000000000000000
*RIP 0xffffffff84345da2  RFLAGS 0x00000246 [PF ZF IF]
--- code -----------------------------------------------------------------------
   0xffffffff84345d92: 65488b042528000000  mov rax, qword ptr gs:[0x28]
   0xffffffff84345d9b: 4889442450          mov qword ptr [rsp + 0x50], rax
   0xffffffff84345da0: 31c0                xor eax, eax
=> 0xffffffff84345da2: 488d442410          lea rax, [rsp + 0x10]
   0xffffffff84345da7: 4889642430          mov qword ptr [rsp + 0x30], rsp
   0xffffffff84345dac: 4889442420          mov qword ptr [rsp + 0x20], rax
   0xffffffff84345db1: 488d442408          lea rax, [rsp + 8]
   0xffffffff84345db6: 4889442428          mov qword ptr [rsp + 0x28], rax
   0xffffffff84345dbb: 488b05de9a6a02      mov rax, qword ptr [rip + 0x26a9ade]
--- stack ----------------------------------------------------------------------
0xffff980a8097fee0 +0x00: 0x0000000000000001
0xffff980a8097fee8 +0x08: 0x00007f76b7515040 -> 0x0
0xffff980a8097fef0 +0x10: 0x0000000000000000
0xffff980a8097fef8 +0x18: 0x46be85ba05eb0a00
0xffff980a8097ff00 +0x20: 0x0000000000400000 -> 0x10102464c457f
0xffff980a8097ff08 +0x28: 0xffff980a8097ff58 -> 0x1
0xffff980a8097ff10 +0x30: 0xffff949042a81a80 -> 0x400000 -> 0x10102464c457f
0xffff980a8097ff18 +0x38: 0xffffffff8524399e -> 0xffff21840f40e780
```

- `*` marks the registers that changed since the last stop, from the first `context()` on.
- `=>` marks the instruction at the pc. On x86 and other variable-length code the instructions
  before it are a guess: a decoding of the preceding bytes that ends at the pc.
- `->` follows a stack word that is a pointer, up to three times, or to a string.
- The process line is there when osi_isf is loaded; the view never loads it.
- `context("regs", "code")` prints only those sections (`regs`, `code`, `stack`);
  `dbg.context_sections` is the default. `cpu=` shows another vCPU.
- Colour is used on a terminal, unless `NO_COLOR` is set, and lines are cut to its width.
  `context_text()` returns the view as plain text.
- Memory that can't be read is shown as `unreadable`.

Under KVM there are no address hooks or callbacks, so `breakpoint()` raises `NotImplementedError`;
`interrupt()`, the reads and writes, `step()` and `cont()` work, with the registers synchronized
from KVM at each stop (`tests/pydbg_kvm.py`, x86_64).

### Symbols, backtraces and source lines

```python
dbg.symbols.isf = "vmlinux.isf.json.xz"     # not needed with an image that has one, or osi_isf loaded
dbg.symbols.add("build/frames")             # the program's file, for names and lines (optional)
dbg.symbols.add("build/libframes.so")
dbg.breakpoint("__x64_sys_read")
dbg.wait()
print(dbg.bt())
```

```text
#0  0xffffffff9dd45e80 __x64_sys_read (kernel)
#1  0xffffffff9ec3f814 do_syscall_64+0x54 (kernel)
#2  0xffffffff9ee0012f entry_SYSCALL_64_after_hwframe+0x76 (kernel)
#3  0x00007fed6fe35372 deepest+0x12 (frames) at /src/frames/sys.h:64  [entered the kernel here]
#4  0x00007fed6fe3539e middle+0x1e (frames) at /src/frames/frames.c:48
#5  0x00007fed6fe353be middle+0x3e (frames) at /src/frames/frames.c:43
#6  0x00007fed6fe353be middle+0x3e (frames) at /src/frames/frames.c:43
#7  0x00007fed6fe353e1 go+0x11 (frames) at /src/frames/frames.c:51
#8  0x00007fed6fe35415 callback+0x25 (frames) at /src/frames/frames.c:70
#9  0x00007fed6fe2c44e frames_inner+0x1e (libframes.so) at /src/frames/frames.c:21
#10 0x00007fed6fe2c4d3 frames_outer+0x13 (libframes.so) at /src/frames/frames.c:26
#11 0x00007fed6fe35433 run+0x13 (frames) at /src/frames/frames.c:104
#12 0x00007fed6fe3565b _start_c+0x21b (frames) at /src/frames/frames.c:118
#13 0x00007fed6fe352d3 _start+0xe (frames)
```

Nothing is loaded before the first question: `dbg.symbols`, `dbg.bt()`, a breakpoint by name. It then
loads osi_isf, which needs the kernel's ISF, if it is not loaded.

- **The kernel's names** come from its own kallsyms in guest memory, modules included, at the address
  where KASLR put it.
- **A program's names** come from the files mapped in the current process: position-independent ones,
  shared libraries and the vdso too. The dynamic symbols and the unwind information are in guest
  memory, so exported functions have names and backtraces work without any file on the host. For the rest,
  say where copies are: `dbg.symbols.add("build/server")` for a file with symbols or a debug file,
  `dbg.symbols.sysroot = ["rootfs"]` for a directory with the guest's files at their paths (links that
  lead out of it are not followed).
  `dbg.symbols.debug_dirs` (`/usr/lib/debug`) is searched by build id. A host file is used only when it is
  the build that the guest runs: the build ids, or the code in memory, are compared. `info files`
  shows what is used, and why a file is not. Pages that the guest has not loaded can't be read, and
  what is in them is missing.
- `dbg.symbols.at(addr)` and `.name(addr)` resolve an address, `.line(addr)` gives its file and line,
  `.find(name)` what a name stands for: `read`, `libc.so.6!read`, `kernel!vfs_read`, `read+0x10` or
  `file.c:12`. An address that no symbol covers is shown as `module+0x1234`.
- `dbg.breakpoint(name)` takes the same names. One in a program is for the current process only,
  unless you give a filter (`procname=`, `asid=`, ...): other processes can have other code there, and a
  child made by fork has another address space. In kernel mode, a name that the kernel and the program
  both have needs its module: `server!memcpy`. The breakpoint is at the function's first instruction, where
  gdb would go past the prologue.
- **Source lines** need DWARF line tables (versions 2 to 5) in the file or its debug file. Paths are as the
  compiler recorded them; `dbg.symbols.map_source("/build/src", "src")` says where they are here. Add a
  `vmlinux` with debug information for the kernel's.
- `dbg.bt()` is a list of frames, innermost first, from the kernel through the system call or exception
  into the program. `frame.how` says how each was found, and `frame.sure` whether that is certain:

  | `how` | from |
  |---|---|
  | `cfi` | the program's `.eh_frame` or `.debug_frame` |
  | `orc` | the x86_64 kernel's unwind tables |
  | `code` | AArch64: the function's instructions show where its return address is |
  | `entry` | the pc is at a function's first instruction |
  | `trap` | the registers that the kernel saved when it was entered |
  | `frame pointer` | a guess (`sure` is False): callers can be missing. So is every frame after it |

- A backtrace that does not reach the outermost frame says why it ends (`bt.end`). Nothing is made up from
  what else is on the stack.
- Functions that the compiler inlined have no frame of their own; the line is the inlined code's.
- Backtraces work on x86_64 and aarch64 guests with 64-bit programs. On others a backtrace is the
  innermost frame. There are no local variables.

### From an editor: the Debug Adapter Protocol

`dbg.serve_dap()` serves the [Debug Adapter Protocol](https://microsoft.github.io/debug-adapter-protocol/),
so an editor can attach to the running script and debug the whole guest:

```python
server = panda.dbg.serve_dap()                  # 127.0.0.1:4711
server = panda.dbg.serve_dap(path="/run/user/1000/panda.sock")      # or a Unix socket
panda.run()
```

- A thread is a vCPU. Every stop stops all of them, whoever made it: the editor, a script's
  breakpoint, `dbg.stop()` in a callback, or an attached gdb.
- The editor has the registers (which it can set), the stack, memory, disassembly, breakpoints on
  instructions, step in, over and out, and pause.
- With [symbols](#symbols-backtraces-and-source-lines), it has the call stack, the source files and
  breakpoints on their lines. A guess in the call stack is marked `[guess]`. A breakpoint on a line is
  found in the process that the VM is stopped in, so stop the VM in the program before you set one.
  Steps are instructions, not lines. An outer frame shows the registers that unwinding recovered, and
  its variables are not shown. Without symbols the call stack is one frame, the pc.
- A breakpoint's condition is a Python expression with `$<register>`, and `cpu`, `dbg` and `panda`:
  `$rdi == 3`. A hit condition is `N` (that hit only), or `==`, `>`, `>=`, `<`, `<=` or `%` and a
  number.
- The debug console is `dbg.repl()`'s prompt: Python, and the shorthand.
- One client at a time. When it disconnects, or its connection is lost, its breakpoints are
  deleted and the VM runs on. The VM stays stopped if it was at a stop when the client attached, or
  is at one that is not the client's alone: a script's breakpoint, `dbg.stop()`, step or
  `interrupt()`, or an attached gdb's. A client can attach again.
- Under KVM there are no breakpoints, step over or step out.

**Whoever can connect can run Python in the process, as you.** The server listens on loopback
only, which every user and process of the computer can reach; a Unix socket is made with mode 0600,
for you alone. To debug from another computer, forward the port with ssh. `allow_remote=True`
allows another `host=`, with no password and no encryption. A web page cannot use the port: a
connection ends at the first byte that is not DAP.

Neovim, with [nvim-dap](https://github.com/mfussenegger/nvim-dap):

```lua
local dap = require('dap')
dap.adapters.panda = { type = 'server', host = '127.0.0.1', port = 4711 }
-- a Unix socket: { type = 'pipe', pipe = '/run/user/1000/panda.sock' }
dap.run({ type = 'panda', request = 'attach', name = 'panda' })
```

VS Code only starts a debug type that an installed extension contributes, and there is none for
`panda` yet. With one, `launch.json` is:

```json
{ "type": "panda", "request": "attach", "name": "panda", "debugServer": 4711 }
```

`"stopOnEntry": true` in the configuration stops the VM on attach.

## PyPlugin

A `PyPlugin` is a class that groups an analysis's callbacks and state so it can be loaded into
any `Panda`: subclass it, register callbacks in `__init__(self, panda)`, read arguments with
`self.get_arg(name)`, and load it with `panda.pyplugins.load(MyPlugin, {"arg": "value"})`. Methods
marked `@PyPlugin.ppp_export` can be called by other PyPlugins through `self.ppp.<Class>`.

No test in this repository loads a PyPlugin yet, so there is no example here; see the
[reference](../reference/python.md#pandare2.pyplugin.PyPlugin).
