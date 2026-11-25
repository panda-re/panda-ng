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
- `physical_memory_read(addr, length)` and `physical_memory_write(addr, data)` take guest
  physical addresses; `virt_to_phys(cpu, addr)` translates one.
- `read_str(cpu, addr)` reads a C string.

### Memory that isn't paged in

A read of a page the guest hasn't touched yet, has swapped out, or whose file contents aren't in
the page cache fails, even though the program would read it fine: the page has no translation
until the guest kernel makes one. `fault=True` asks the guest to page it in:

```python
data = panda.virtual_memory_read(cpu, addr, 4096, fault=True, asid=asid)  # also read_str,
panda.virtual_memory_write(cpu, addr, data, fault=True, asid=asid)        # virtual_memory_write
```

The request is served the next time one of the process's threads runs in user mode: that thread
makes `madvise(addr, len, MADV_POPULATE_READ)` (`MADV_POPULATE_WRITE` for a write), its registers
are put back, and the range is read or written. The guest kernel decides, with its own locks and
rules, so an address it won't map raises `PageInFailed` with the guest's `errno` (`ENOMEM` for no
mapping, `EFAULT` past the end of a file or for `PROT_NONE`), and the process gets no signal.
Your code is never run again because of it.

Where you can wait for that:

- From a `queue_blocking` function (or any other thread of yours) the call waits and returns the
  bytes. Pass `asid=panda.current_asid(cpu)` taken where the process was running: off the vCPU
  threads, `cpu`'s current process is whatever it last ran.
- Inside a callback the guest can't run, so `fault=True` returns only what is already there and
  raises `PageInWouldBlock` otherwise. Use the completion form, from any callback, in user or
  kernel mode:

```python
def done(data, error):          # later, on a vCPU thread
    if error is None:
        print(data[:16].hex())

panda.pagein.read(panda.current_asid(cpu), addr, 64, done)
```

Errors are all `PageInError`s: `PageInFailed` (the guest refused the range), `PageInTimeout`
(no thread of the process ran in user mode within the timeout, 5 s of guest time by default: it
exited, is blocked, or never ran), `PageInCancelled` (a snapshot was loaded first) and
`PageInRefused` (not attempted: during record/replay, under KVM, on the i386 target, for a 32-bit
task on an x86_64 or ppc64 kernel). The guest sees a `madvise` its program
didn't make (seccomp, `strace` and audit see it too), and the effects of paging in: resident
memory and fault counts, accessed and dirty bits, page-cache and swap I/O during which other tasks
run, and for writes copy-on-write and dirty pages. It needs Linux 5.14 or later; an older kernel
answers `EINVAL`.

### System calls injected into a task

`panda.inject` has a task make system calls for you, and then go on as if nothing happened. A
generator chooses the calls one at a time; each `yield syscall(...)` is one call, and evaluates to
its value (a negative `errno` on failure):

```python
from pandare2.inject import syscall

def hostname(ctx):
    pid = yield syscall("getpid")
    buf = yield from ctx.alloc(4096)                # anonymous memory, unmapped at the end
    yield from ctx.write(buf, b"/etc/hostname\0")
    fd = yield syscall("openat", -100, buf, 0, check=True)   # check: raise InjectFailed
    n = yield syscall("read", fd, buf + 256, 200)
    name = yield from ctx.read(buf + 256, n)
    yield syscall("close", fd)
    return pid, name

s = panda.inject(hostname, asid=asid)       # from any callback, the main loop or a thread
s.done(lambda result, error: print(result, error))
```

Where the calls run:

- `asid=` (or `cpu=`, its current address space): the next time any thread of the process runs
  in user mode. `task=` targets one thread by the engine's task key (syscalls2 declares it).
- `cpu=cpu, before_syscall=True`, from a syscalls2 entry callback: before the call the task is
  making. That call waits until the generator is done, then runs; its entry is delivered again,
  and `panda.inject.resumed(cpu)` is true for it.
- `panda.inject.rewind(asid, sp, ret_pc, nr, args, length, gen=...)`, for a hook inside the guest
  kernel (a guest module's system-call entry hypercall) that had the kernel skip a call: the
  generator runs when the task is back in user mode at `ret_pc`, then the task goes back to its
  trap with `nr` and `args` and makes the call after all. `panda.inject.rewound(asid, sp, pc)`
  tells the hook that a call it sees is that one coming back.

Between calls the generator runs on the vCPU's thread with the task current. `ctx.read` and
`ctx.write` use the task's memory with its own permissions (a write never reaches a read-only or
shared copy-on-write page) and page it in with an injected `madvise` when needed. Call numbers
come from the task's ABI (`ctx.abi`: `"x86_64"`, `"i386"`, `"aarch64"`, `"arm"`, `"riscv64"`,
`"mips_o32"`, `"mips_n64"`, `"ppc"`, `"ppc64"`, `"loongarch64"`); give a number instead of a name
for a call the table lacks. Names are the kernel's: on the 32-bit ABIs a call with a 64-bit time
variant has it under the plain name, so `syscall("clock_nanosleep")` is the time64 call there
(64-bit `struct timespec`), and the old one is `"clock_nanosleep_time32"`; `nanosleep`, which has
no time64 variant, is under its plain name everywhere. `s.result(timeout)` waits for the generator's return value from a
`queue_blocking` function or another thread of yours; inside a callback use `done`.

Errors are `InjectError`s: `InjectRefused` (during record/replay, under KVM, a target or task
without an injector, a `fork`, `vfork`, `clone` or `clone3`, whose child would come back with the
injected registers), `InjectTimeout` (5 s of guest time by default), `InjectCancelled` (a
snapshot was loaded first, or `s.cancel()`), `InjectAbandoned` (the thread left the call another
way: a signal handler that `longjmp`s). The guest sees system calls its program didn't make
(seccomp, `strace` and audit see them too). Starting a recording is refused while a task is
inside an injected call.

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
registers `fn` the same way. Callbacks need TCG: under `accel="kvm"` only `main_loop_wait`, `after_machine_init`
and `after_loadvm` fire, and the other decorators raise `NotImplementedError`.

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
callback, `block_translate` (the hooks and syscalls2 plugins) or coverage is registered, QEMU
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
  with `panda.arch.get_arg(cpu, n, convention="syscall")`.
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

## PyPlugin

A `PyPlugin` is a class that groups an analysis's callbacks and state so it can be loaded into
any `Panda`: subclass it, register callbacks in `__init__(self, panda)`, read arguments with
`self.get_arg(name)`, and load it with `panda.pyplugins.load(MyPlugin, {"arg": "value"})`. Methods
marked `@PyPlugin.ppp_export` can be called by other PyPlugins through `self.ppp.<Class>`.

No test in this repository loads a PyPlugin yet, so there is no example here; see the
[reference](../reference/python.md#pandare2.pyplugin.PyPlugin).
