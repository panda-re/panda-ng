# Snapshots and fast restore

There are two ways to put a guest back to an earlier state. QEMU snapshots save the whole VM
(RAM, devices and disk) into the qcow2 image, and last. Fast restore keeps RAM and device state
in host memory and copies back only the pages written since, for loops that restore thousands
of times, such as fuzzing.

## QEMU snapshots

`revert_sync(name)` loads a snapshot from the image; every analysis on an mkimage image starts
with `revert_sync("root")`. Save one with `panda.snap(name)` or the monitor's `savevm`, and
delete one with `delvm`. From `tests/api.py`:

```python
--8<-- "tests/api.py:snapshots"
```

`panda.snap(name)` stops the VM, saves, and continues. Called from a blocking function it returns
once the snapshot is taken; called from a callback it only queues the save for the main loop,
which is how the fuzz loop below takes its snapshot at a system call. `@panda.cb_after_loadvm`
runs after every load, before guest code runs.

Snapshots are internal to the qcow2 file, so they travel with it, including between hosts with
different page sizes (an arm64 host with 16K pages and an x86_64 host with 4K pages). To keep the
image unchanged, work on a copy, as `tests/run.sh` does.

A snapshot only loads into the same machine: the same RAM size, devices and CPU model. pandare2
restores an mkimage image with the arguments its `.json` gives, which is why images should be
built with the engine that runs them.

`Panda.delvm(name)` stops the VM and doesn't start it again; use the monitor's `delvm`, as above.

## Fast restore

`panda_fast_snap()` copies RAM and device state into host memory and turns on dirty-page
tracking. `panda_fast_restore()` puts them back, copying only the pages written since the
snapshot or the last restore, and leaves the VM stopped. There is no pandare2 wrapper yet: call
them through `panda.libpanda`, from the main loop with the VM stopped.

`tests/fuzz.py` is a fuzzing loop. When `cat` enters `openat` for `/etc/os-release`, it takes the
snapshot: stop the VM, queue the snapshot and a continue on the main loop. The `--fast` option
chooses fast restore over a qcow2 snapshot.

```python
--8<-- "tests/fuzz.py:snap"
```

Each iteration stops the VM, restores, writes the next input over the path in `cat`'s memory, and
continues. Two more syscalls2 callbacks (a `read` on fd 3, a `write` on fd 2) see whether `cat`
found the file, record the outcome and call `next_input` again.

```python
--8<-- "tests/fuzz.py:loop"
```

Run it with fast restore:

```sh
$PANDA_PYTHON tests/fuzz.py ~/panda-images/debian-13-x86_64.json 100 --fast
```

It reports iterations per second, and the counters from `panda_fast_info()`. `tests/run.sh` runs
it without `--fast` (qcow2 snapshots); `tests/fastrestore.py`, also in the default suite, checks
fast restore itself.

The other calls: `panda_fast_delete()` frees the snapshot and stops dirty tracking;
`panda_fast_verify()` compares all RAM with the snapshot and returns the number of pages that
differ (0 right after a restore; a test aid, it reads all RAM); `panda_fast_info()` returns
counters as `key=value` text, such as `restores`, `full_restores`, `last_pages`, `last_mode` and
`last_us` (the last restore's RAM and device parts, in microseconds).
`engine/src/include/panda/panda_api.h` documents each.

A restore copies back the RAM pages written since (a pflash's storage counts: its writes are
logged like stores to RAM), then loads the device state over the devices as they are; it does not
reset the machine first, as `loadvm` does. On debian-13-aarch64 a restore took 37 ms (median of
500) before these two changes and ~1.8 ms in a 30-restore check after them, most of it the device
load. The second figure is a smoke check on a busy host, not a timing run.

### Transient analysis state

Full loads, machine resets and fast restores abandon pending host-side syscall analysis
before replacing guest execution. Native plugins can register one
`panda_register_transient_reset` hook per loaded owner to discard their own transient
state. These hooks must be idempotent and must not write guest state or change persistent
registration/filter policy; they are removed before the owner unloads.

Cancellation is not a success notification: it also happens if a destructive transition
later fails. A fast restore rejected before changing RAM leaves analysis state alone.
A fast restore does not fire `after_loadvm`: it returns the machine it snapshotted to an
earlier state, so plugin state derived from the kernel (OSI's, for example) stays valid, and
restore loops don't pay to rebuild it. Transient-reset hooks are its notification. This cancellation API is not permission to
detach a live syscall injector whose guest registers still need restoration.

An ordinary snapshot load can call cancellation more than once (machine reset,
then state loading); hooks must not assume one cancellation per load. Only the
successful `after_loadvm` notification of a full load is exactly once. `tests/lifecycle.py`
exercises the public hooks on real x86_64/aarch64 guests, including unregister,
re-register, rejected operations and hardware reset. Mixed pending/held/injected
slot cancellation and atomic detach refusal are tested separately by the actual-C-body
host harness `tests/static/lifecycle.py`; it does not establish end-to-end injected-syscall guest conformance.

### Edge coverage

`Panda.enable_fast_coverage()` turns on AFL-style edge coverage for a fuzzing loop: each executed
block does `map[cur ^ prev]++` and `prev = cur >> 1`, where `cur` is a hash of the block's
physical address, into a byte map in host memory (64 KiB by default; any power of two from 256
bytes to 16 MiB). It returns the map as a writable `memoryview` over the engine's own bytes;
`fast_coverage_map()` returns it again, `fast_coverage_clear()` zeroes it and
`disable_fast_coverage()` turns coverage off. `filter_lo` and `filter_hi` limit it to blocks whose
virtual address is in that range (user space, or one program). From C: `panda_cov_enable`,
`panda_cov_map`, `panda_cov_map_size`, `panda_cov_clear`, `panda_cov_disable`.

Across a fast restore, `prev` goes back to its value at the snapshot, so every lap starts from the
same edge; the map is left alone, so read a lap's map before restoring and clear it after (or keep
it, to accumulate over laps). Turn coverage on before `panda_fast_snap`, with the VM stopped: it
flushes the translated code, since blocks are instrumented as they are translated. Block ids come
from physical addresses, so they are the same in every lap and for every virtual address that maps
the code (a CF_PCREL block on x86_64 and aarch64 is one block for all of them). Each block runs a
QEMU plugin callback (no register sync) while coverage is on; PANDA's own callbacks can be on at the
same time. `tests/fastcov.py` checks the maps are exact from lap to lap.

### Per-process block coverage (drcov)

For coverage of whole programs rather than a fuzzing map, the engine keeps a block list: which
blocks ran, per address space, once each (`Panda.enable_block_coverage(lo, hi, edges=False)`,
read with `Panda.block_coverage()` and `Panda.block_coverage_edges()`, cleared with
`Panda.block_coverage_clear()`). Only blocks starting in `[lo, hi)` are instrumented.

`pandare2.drcov.DrcovCollector` records it per process and writes DynamoRIO drcov v2 files, which
Lighthouse, Cartographer and bncov load. osi_isf names the processes and their program files:

```python
from pandare2.drcov import DrcovCollector

panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_isf")
cov = DrcovCollector(panda, process="md5sum", edges=True)   # process=None: every process

@panda.queue_blocking
def drive():
    panda.revert_sync("root")
    cov.reset()          # after every snapshot load: the processes seen so far have ended
    cov.start()
    panda.run_serial_cmd("md5sum /etc/os-release")
    panda.end_analysis()

panda.run()
summary = cov.write("out/")   # out/md5sum-<pid>-0.drcov, .edges.csv, summary.json
```

A record is one process's program: the process (pid, start time) until its next exec, whatever
its address space id. A vfork child before its exec and each exec are separate records. Tracking and writing are in C; the process filter is per vCPU. Blocks
in mappings without a file (the vDSO, JIT code) are counted as `unmapped` in the summary.
osi_isf's services are also there for other analyses: `osi_isf_current_process_key`,
`osi_isf_current_process_name`, `osi_isf_get_images` and the `on_osi_isf_program` event.

### Process filters

The process filter that per-process coverage uses is an engine service of its own: up to 64
filters, each by pid, by name (comm; a name of more than 15 characters also matches its first
15), by name prefix, or by exact process (pid, start time). Per vCPU, the engine keeps a mask of
the filters the current process satisfies, from the process provider (osi_isf):

```python
panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_isf")
fid = panda.proc_filter_add(name="md5sum")       # or pid=, prefix=, pid= and start=

@panda.cb_proc_filter_changed
def changed(cpu, old, new):                     # only when the vCPU's mask changes
    if (old ^ new) >> fid & 1:
        print("md5sum", "on" if new >> fid & 1 else "off", "on vCPU", cpu.cpu_index)
```

`panda.proc_filter_match(cpu, fid)` and `panda.proc_filter_mask(cpu)` read the mask (in C,
`panda_proc_filter_match` and `panda_proc_filter_mask`: one load). The mask is evaluated when the
provider reports a task switch or a program start, so an exec into a matching name matches from
the program's first instruction, and again after a snapshot load or a reset. Each process's result
is cached by its key, so a name is compared once per process, not at every switch. With no filter
registered nothing runs per switch.

A filter does not need the provider to be loaded first. Without one, the filter is kept, pending:
it matches no process, and the provider adopts it when it registers (`proc_filter_status()` is
-ENODEV meanwhile). pandare2 loads the provider itself when a filter (or a hook's `procname=`)
needs one, nothing provides it, the guest is Linux (`os_version`, `-os linux-...`) and the ISF is
known (the `generic=` image's `isf`). It loads `osi` with `disable-autoload` and then `osi_isf`,
before `run()` at startup unless you loaded them by then, and during the run at once. So with
such an image, the two `load_plugin` lines above can be left out:

```python
panda = Panda(generic="debian-13-x86_64.json")  # an image from pandare2.mkimage, with its ISF
fid = panda.proc_filter_add(name="md5sum")     # osi and osi_isf load at startup
```

Otherwise the filter keeps waiting. A filter that still has no provider once startup is over is
named in the engine's startup report, the same one that names unbound event subscriptions. By
default this fails startup, and pandare2 raises `EventsUnboundError` with the report and with
what it lacked to load osi_isf: an OS that is not Linux, no `generic=` image, or an image without
an ISF. With `PANDA_EVENTS_STRICT=0` startup only warns, and the filter matches once a provider
loads. During the run, pandare2 warns with the same reason. Nothing is loaded and nothing runs
unless a filter is added.

The provider must also be able to follow tasks; osi_isf decides when it pairs its ISF with the
running kernel, so a filter added before that is accepted. Once it cannot (an ISF that isn't this
kernel's, no current task, no `finish_task_switch` hook), adding a filter fails (-EOPNOTSUPP) and a
warning says what is missing and that the registered filters match nothing. In C, a provider's
`can_follow` gives a reason code (`panda_why`, `PANDA_WHY_*` in `panda/proc-provider.h`) along
with the text.
`panda.proc_filter_status()` gives (1, None) when filters follow, 0 while undecided, or the error
and its reason.

#### Is it active, and if not, why

Each filter, each callback or hook with a filter, and the provider's task-switch watch (what
filters and per-process coverage follow) has a status record: active, pending (it becomes active
without more from you: a provider loads, or pairs with the kernel), unavailable (it never runs as
things stand), or disabled. Each record has a reason code (`PANDA_WHY_*`), who decided it (the
engine, or the provider) and the reason in words. The records are computed when asked, from what
the engine already keeps, so they cost nothing on any dispatch path.

```python
h = panda.cb_before_block_exec(fn, procname="md5sum")
print(h.status)
# callback before_block_exec 'fn': pending [no_provider, engine]: no process provider is registered ...
for st in panda.proc_status():     # the provider, every filter, every filtered callback and hook
    print(st)                       # st.state, st.code, st.source, st.reason; bool(st): active
# process provider: unavailable [isf_mismatch, osi_isf]: osi_isf cannot follow tasks: the ISF is not this kernel's: ...
```

| code | state | when |
|---|---|---|
| `no_provider` | pending | no process provider is registered (or it cannot report task switches) |
| `strict_unbound` | unavailable | still none after startup, in strict mode: startup failed |
| `provider_pairing` | pending | the provider has not paired with the running kernel yet |
| `isf_mismatch` | unavailable | the provider's ISF is not this kernel's |
| `cap_missing` | unavailable | no way to read the current task, its pid or its name (the text names the symbol) |
| `hook_failed` | unavailable | the task-switch report could not be put in |
| `type_unfilterable` | unavailable | the callback type cannot carry a process filter |
| `filter_removed` | unavailable | none of its filters is registered any more |
| `disabled` | disabled | its owner disabled it |

A callback or hook is active when any of its filters is. An active record may still carry a
note: on a kernel without a rename hook, that names are read again at every task switch.
`ProcFilter.status` gives one filter's record, `Hook.status` a hook's (its `proc_mask`'s record, or
disabled), and `panda.proc_mask_status(mask)` the record of anything that runs under a mask of
filter ids (a hook's `proc_mask`). In C:
`panda_proc_watch_status`, `panda_proc_filter_status_of`, `panda_proc_mask_status`,
`panda_callback_status` and `panda_callback_type_status` fill a `PandaWatchStatus`
(panda_api.h), and `panda_why_name` names a code.
A pid filter matches whichever process holds the pid; `pid=` with `start=` pins one process. The
mask is decided at the provider's switch point, so kernel code on the way into a process still
counts for the one switched out; user code is always attributed to its own process. There is no
user-mode-only filter: kernel threads match by pid or name like processes. A process's name is
its thread group leader's comm (what `ps` shows); a thread naming itself does not change it. While
a name filter is registered, a rename (prctl, a write to `/proc/<pid>/comm`, and the name an exec
gives) is seen at once: osi_isf hooks the kernel's rename (`perf_event_comm`, else
`__set_task_comm`) only then. On a kernel whose ISF lacks those, the name is read again at every
task switch while a name filter is registered, so a rename is seen at that vCPU's next switch.

Hooks take a process filter too: `panda.hook(addr, procname="md5sum")` (or `pid=`, or
`proc_filter=fid` for a filter made as above) runs only in that process; in C, `struct hook`'s
`proc` (a spec) or `proc_mask` (filter ids). The `Hook` that `panda.hook` returns can change its
filters later (`h.proc_filter = [fid]`, or None for every process), and removing a filter clears it
from the hooks that use it. See plugins/hooks/README.md, "Process filters" and "Hooks by id".

So do the block, instruction and memory execution callbacks. The dispatcher checks a callback's
filter before calling it, so on a vCPU in another process the callback is not entered at all (for
a Python callback, that vCPU never takes the GIL for it):

```python
@panda.cb_before_block_exec(proc_filter=fid)    # a list of ids for any of them
def blocks(cpu, tb):
    ...
blocks.proc_filter = [fid, other]                # change it later; None for every process
```

`panda.cb_XYZ` (as a decorator, with or without arguments, or called as `panda.cb_XYZ(fn, ...)`)
and `register_callback` return a `Callback` handle: calling it calls the function, and it has
`proc_filter`, `enable()`, `disable()` and `delete()`. The name (`name=`, or the function's name)
stays an alias for `enable_callback`, `disable_callback` and `delete_callback`; registering a name
again replaces the callback, so give callbacks registered in a loop their own `name=`.
`proc_filter_add` returns a `ProcFilter`, an `int` (its id) with `remove()`. Removing a filter
from Python clears it from the callbacks that use it first, and a callback left with no filter is
disabled.

`procname=` (a name, or a list of names) and `pid=` make the filter for the callback:

```python
panda = Panda(generic="debian-13-x86_64.json")  # a Linux image with its ISF: osi_isf loads by itself

@panda.cb_before_block_exec(procname="md5sum")  # or procname=["md5sum", "sha1sum"], or pid=1234
def blocks(cpu, tb):
    ...
```

Callbacks with the same `procname=` or `pid=` share one filter, removed with the last callback
that uses it: `delete()`, its name registered again, or `proc_filter` set to a list without it.
`procname=`, `pid=` and `proc_filter=` combine: the callback runs where any one of them matches,
and its `proc_filter` lists every id. The filter needs a process provider, as any process filter
does (above): pandare2 loads osi and osi_isf for it when the guest is Linux and the `generic=`
image has an ISF, or you load them yourself; a filter still without one after startup fails it,
with the reason. Registration raises `RuntimeError` when the filter's status is already
unavailable (the provider has found it cannot follow tasks); otherwise `Callback.status` says
whether the callback is active, and why not. Registration can come before `run()`.
`enable()` and `disable()` (and `enable_callback`, `disable_callback`) still apply on top: the
callback runs while it is enabled and its filter matches.

In C, `panda_callback_set_proc_filter(plugin, type, cb, mask)` (plugin.h; mask: bit id per
filter, 0 for every process). Supported for `before_block_exec`, `after_block_exec`,
`start_block_exec`, `end_block_exec`, `before_block_exec_invalidate_opt`, `insn_exec` and the
`virt_mem_*`/`phys_mem_*` callbacks (`panda_callback_proc_filter_supported`); other types refuse
a mask. A callback without a filter costs one load from its own list node more than before. A
filter removed later clears its bit in every vCPU's mask, so its callbacks stop running; a new
filter may get the same id, so clear a removed filter's bit from callbacks (pandare2 does this
for Python callbacks) and hooks first. If
the provider unloads, the filters stay registered but no process satisfies them: every mask
becomes 0 and filtered callbacks and hooks stop running. Filters added then are kept, pending, and
a provider loaded again adopts them all; pandare2 does not load osi_isf again by itself.

### Limits

- TCG only, and not while recording or replaying: both calls return -1 there (under
  `accel="kvm"` too).
- The disk is not restored. A guest that writes to disk between restores sees those writes.
- After anything that rewrites RAM without dirty tracking (a `loadvm`) or reads the dirty bitmap
  (a `savevm` or a migration), the next restore copies all RAM, still correctly.
- With a vhost device that can't log dirty pages (a vhost-user backend without a shared log), each
  restore compares every page instead: still exact, but it reads all RAM. A vhost-user backend
  that logs (`VHOST_F_LOG_ALL` and `VHOST_USER_PROTOCOL_F_LOG_SHMFD`) keeps the dirty-page path,
  including on the machine's shared (`share=on`) RAM backend it maps. Other shared RAM (ivshmem,
  a `share=on` backend that isn't the machine's RAM) is always compared, and a process that maps
  the machine's RAM file on its own, outside vhost-user, writes it untracked.
- Discarding guest RAM zeroes pages without marking them dirty. While a snapshot exists, discards
  are switched off (virtio-balloon keeps the pages the guest gives it, as under VFIO); on a
  machine with a device that needs them or ignores the switch (virtio-mem, hv-balloon),
  `panda_fast_snap` refuses, naming the device.
- Writes through host pointers from `panda_map_virt_to_host` aren't tracked.
- If RAM blocks change after the snapshot (a device with its own RAM, such as a NIC's option
  ROM, is plugged or unplugged), restore refuses (-1); take a new snapshot.

The tests are `tests/fastrestore.py`, `fastrestore_guards.py` (the refusals),
`fastrestore_hotplug.py`, `fastrestore_vsock.py` and `fuzz.py`.
