# Plugins

PANDA plugins are shared libraries that register callbacks with the engine and can offer an API
and callbacks of their own to other plugins and to Python. Use one when an analysis is too hot
for Python (a callback on every block or instruction), or to reuse what panda-ng ships: system
call decoding, OS introspection, hooks and hypercalls.

## The shipped plugins

Every build ships these, for every target (`plugins/config.panda`):

| plugin | what it does |
|---|---|
| [syscalls2](https://github.com/panda-re/panda-ng/blob/main/plugins/syscalls2/README.md) | a callback on every system call's entry and return, with decoded arguments |
| [syscalls_logger](https://github.com/panda-re/panda-ng/blob/main/plugins/syscalls_logger/README.md) | every system call into a SQLite database (entry and return paired, string and buffer payloads), readable as penguin's `syscall` events |
| [osi](https://github.com/panda-re/panda-ng/blob/main/plugins/osi/README.md) | the OS introspection interface: current process and thread, process list, mappings, modules |
| [osi_linux](https://github.com/panda-re/panda-ng/blob/main/plugins/osi_linux/README.md) | osi for Linux, from a kernelinfo file (`kconf_file`) |
| osi_isf | osi for Linux, from a Volatility ISF file (`isf`) of any kernel: DWARF, BTF (with `symbols`) or kernel-lift (with its provenance); KASLR found at run time; a capability report says what it can answer; process facts (threads, argv, exe, cwd, credentials, fds with sockets and pipes, mapping permissions) and, with `lifecycle`, creation, exec, exit, reparenting and pid-reuse events (README) |
| [proc_start_linux](https://github.com/panda-re/panda-ng/blob/main/plugins/proc_start_linux/README.md) | a callback with each new process's auxiliary vector (argv, environment, entry point) |
| [hooks](https://github.com/panda-re/panda-ng/blob/main/plugins/hooks/README.md) | a callback when execution reaches an address (`@panda.hook`) |
| [hypercaller](https://github.com/panda-re/panda-ng/blob/main/plugins/hypercaller/README.md) | dispatches guest hypercalls by magic number (`@panda.hypercall`) |
| [hypersyscalls](https://github.com/panda-re/panda-ng/blob/main/plugins/hypersyscalls/README.md) | system calls reported by an instrumented guest kernel through hypercalls |
| [linux_task](https://github.com/panda-re/panda-ng/blob/main/plugins/linux_task/README.md) | where a Linux kernel keeps the running task (the engine's task locator), for syscalls2 and osi_linux; loaded by them |
| [hw_proc_id](https://github.com/panda-re/panda-ng/blob/main/plugins/hw_proc_id/README.md) | one process identifier on every architecture: a shim over the engine's `panda_current_task_id` |
| cskeleton, cppskeleton, rust_skeleton | starting points for a C, C++ or Rust plugin |

The mkimage images carry the files osi_linux and osi_isf need, and a `Panda` made from one
(`generic=`) passes them to those plugins: `load_plugin("osi_linux")` gets the image's
`kconf_file` and `load_plugin("osi_isf")` its `isf`, unless the arguments name their own.

## Loading a plugin

`panda.load_plugin(name, args)` loads a plugin by name, with its arguments as a dictionary of
strings. Load plugins before `panda.run()`, or from a callback or blocking function while the
guest runs. `tests/guest.py` loads three:

```python
--8<-- "tests/guest.py:plugins"
```

Each plugin's README lists its arguments; booleans are `"true"` or `"false"`. The engine has no
`-panda` command-line option as classic PANDA had: load PANDA plugins from Python, or from
another plugin.

pandare2 looks for plugins in `plugin_path=` if given, then `$PANDA_PLUGIN_DIR`, then the ones
bundled with it. `unload_plugin(name)` unloads one; `run()` unloads them all when it returns.

## Using a plugin from Python

`panda.plugins[name]` is the plugin's C API, loading the plugin first if it isn't loaded.
`@panda.ppp(plugin, callback)` registers a Python function with one of the plugin's callbacks,
and loads the plugin too. From `tests/guest.py`, a syscalls2 callback that reads the file name
`openat` was given, and a proc_start_linux callback that asks osi which process started:

```python
--8<-- "tests/guest.py:ppp"
```

The callback's arguments are the plugin's: syscalls2's are the CPU, the pc, then the system
call's arguments. syscalls2 picks its system call tables from the OS name pandare2 gives the
engine (the image's `os`, or `os_version=`). It has Linux tables for i386, x86_64, arm, aarch64,
mips, mips64, ppc, ppc64 and riscv64 (`plugins/syscalls2/generated-in/`).

## Writing a C plugin

A plugin is a C or C++ file with `init_plugin`, which registers its callbacks, and
`uninit_plugin`. Start from `plugins/cskeleton`. This one, from `examples/consumer`, counts
blocks and offers the count as a function:

```c
--8<-- "examples/consumer/plugin/blockcount.c"
```

A plugin reading the arguments of a Linux kernel function it hooked, at the function's first
instruction, uses `panda_kernel_func_arg(cpu, n, &value)` (`panda/plugin.h`): the kernel's calling
convention on each architecture (the registers, then the stack; on ppc64 only the registers), in one
table the engine and pandare2 share. `panda_kernel_func_arg_loc` says where argument `n` is, or
that the architecture has no answer for it. It is not the system-call ABI (`panda_get_syscall_arg`).

`buildPandaPlugin` in the flake's `lib.<system>` compiles every `*.c` in a directory against the
engine's headers, for each target in `targets` (default x86_64, aarch64 and riscv64), into
`lib/panda/plugins/libpanda-<pname>_<arch>-softmmu.so`, the name `load_plugin` looks for. Its
other arguments are `buildInputs` and `extraCFlags`. From the consumer flake:

```nix
--8<-- "examples/consumer/flake.nix:plugin"
```

`pluginDirWith [ ... ]` makes a plugin directory holding panda-ng's plugins and yours, for
`$PANDA_PLUGIN_DIR`:

```nix
--8<-- "examples/consumer/flake.nix:script"
```

The script loads the plugin like any other, and calls its function through cffi on the same
library:

```python
--8<-- "examples/consumer/count.py:load"
```

A plugin built this way works with the engine it was built against. It also works with the
wheel's engine while both come from the same engine source revision.

`buildPandaPlugin` links the plugin against its target's engine (`-l:libpanda-<arch>-softmmu.so`),
as panda-ng's own plugins are: pandare2 loads engines `RTLD_LOCAL`, so the plugin finds the
engine's symbols through that dependency, and binds to its own engine when a process has
`Panda`s of two architectures. A plugin built without it still loads, with a warning: pandare2
then puts its engine in the global scope, and the process can't have a `Panda` of another
architecture.

To add a plugin to panda-ng itself, put it in `plugins/<name>/` with a `meson.build` (copy
cskeleton's) and add its name to `plugins/config.panda`. A plugin that offers callbacks to
others declares them in `<name>_int.h`; the build generates the `<name>_ext.h` that users
include.

## Rust plugins

`rust/panda-bindings` is the crate `panda`: bindgen output of `include/panda.h` for every
target, one Cargo feature per target. `plugins/rust_skeleton` is a plugin that uses it: an
`init_plugin` that registers a block callback. It is built for every target with the other
plugins and ships with them, so `panda.load_plugin("rust_skeleton")` finds it.

This is experimental. No test loads a Rust plugin yet; CI only checks that the bindings compile
for every target feature.
