# syscalls2 maintenance

**Note:** This document is work in progress. `README.md` describes the plugin's callbacks and API.

In this document we highlight how support for new operating systems can be added to `syscalls2`. Overall, this is a three step process:

A. Extract the system call prototypes for the new OS. The prototypes in general consist of the system call *number* and function *signature*. (For Linux this and step B are one command: see below.)

B. Generate headers and source files from the prototypes, so that `syscalls2` will be able to intercept the system calls for the target OS.

C. Modify the hand-written syscalls2 code to include the profile for the new target.

## Linux: one command

From the repository root:

```sh
nix run .#regen-syscalls
```

It runs `scripts/regen.sh` on the flake's pinned kernel source (nixpkgs' `linux_latest`, the
version is in the first line of each table), which

1. writes `generated-in/linux_<abi>_prototypes.txt` for x64, x86, arm (EABI and the ARM-private
   calls), arm64, riscv32, riscv64, loongarch64, mips (o32), mips64 (o32, n64 and n32 by number), mips64n32 and ppc/ppc64
   with `scripts/linux_prototypes.py`: numbers from the kernel's `*.tbl` for each ABI, prototypes
   from `include/linux/syscalls.h` (its `#if`s evaluated for the ABI) and the arch's own
   declarations (its docstring has the rules); known retired calls keep the historical
   signatures in `RETIRED`, with numbers and ABI membership still taken from the kernel table.
   An implemented system call with no prototype fails the run;
2. runs `scripts/make_all_generated.sh`, which rewrites `generated/` from every table and
   `generated-in/context_target.json`.

The flake check `syscalls2-tables` (part of `nix flake check`) regenerates both and fails when
the committed files differ, so a table can't go stale or be edited by hand. Removing an
implementation from Linux does not remove the need to trace it in older guests. Maintain
`RETIRED` when a kernel update drops a declaration or replaces an entry with `sys_ni_syscall`;
`scripts/test_linux_prototypes.py` checks representative historical ABIs and exclusions during
regeneration. `ABI-COMPATIBILITY.md` records the comparison with `hrw/syscalls-table`, which also
lists some reserved, unimplemented numbers and omits some retired calls. A nixpkgs bump that moves
`linux_latest` makes the check fail until `nix run .#regen-syscalls` is committed with it.

Without nix: `PYTHON=<python3 with jinja2> plugins/syscalls2/scripts/regen.sh <linux source
tree or .tar.xz>`.

## Dispatch

`syscall_parser.py` writes each profile's table (`generated/syscall_table_<os>_<arch>.cpp`, from
`generated-tpl/syscall_table.tpl`): per number its arguments' kinds, flags and callback name id
(`generated/syscall_names.h`). The layers, in the plugin:

- `sc2_tables.h`: the tables' types, pure data;
- `sc2_subs.h`: the subscriber lists' interface (`sc2_add`, `sc2_remove`; published lists the
  dispatch runs without a lock; each change recomputes the engine's wants of the list's numbers);
- `sc2_dispatch.inc`: the dispatch (decoding by kind, contexts, the engine's deliveries and wants);
- `sc2_compat.h`: the exported `ppp_add_cb_*` / `ppp_remove_cb_*` functions
  (`generated/syscall_ppp_boilerplate_*.cpp`) and the invokers of the positional callback types.

A callback name's type is the first typedef of that name in the target's `syscalls_ext_typedefs`
headers, as before; its invoker converts each decoded argument to that type's (an i386 call on
x86_64 gets the x64 type's widths, zero- or sign-extended as the i386 argument's own type says).

`tests/static/syscalls_dispatch.sh` (the flake check `syscalls2-dispatch`) compiles the dispatch,
the x64 and i386 tables and the PPP functions against a stub engine: the wants after each
subscription change, the arguments each kind gives, the keep decision, contexts and unknown
numbers. `<binary> --bench idle|typed|all|context` times an entry and its return through the
dispatch alone. `tests/syscall_truth.py` (with `SC2_MODE=all|typed`) and `tests/syscalls2_wants.py`
test it on guests.

`tests/static/syscalls2_dump.sh <output file>` prints every row of the generated tables and info for
each of the 13 targets. Run it before and after a change to the generator or its inputs and diff the
two files: that is the change's effect on the data.

## Extracting system call prototypes (Windows)

The files used to generate the Windows prototype files are in the `scripts` folder:

- `make_all_prototypes.sh` - calls `prototype_parser.py` for each target
- `prototype_parser.py` - uses the `prototype_parser_config.py` to create the desired prototype file
- `prototype_parser_config.py` - configuration information needed to generate each prototype

### Windows
The `make_all_prototypes.sh` script already creates prototypes for a great many Windows versions.  It is the next step, generating the support files, that drops many Windows versions from the processing.

TBD:  How to extract system call prototypes for another Windows version

## Generating `syscalls2` support files

`scripts/README.md` says how to set up the scripts' Python environment.

The files used to generate the C/C++ headers and sources are in the `scripts`, `generated-in` and `generated-tpl` folders:

- `scripts/make_all_generated.sh` - calls `syscall_parser.py` for the desired targets
- `generated-in/context_target.json` - per target, the system calls that do not return (`panda_noreturn`) and those that return twice (`panda_doublereturn`: fork, and clone3, whose CLONE_VM callers, pthread_create and posix_spawn, return in the child and the parent with the same address space); specified by `make_all_generated.sh` as input to `syscall_parser.py`.
- `generated-tpl/` - contains template files used by `syscall_parser.py`
- `generated-in/` - contains the prototypes.txt files (Linux: `linux_prototypes.py`; Windows: `make_all_prototypes.sh`) used as input to `make_all_generated.sh`

Some of the files created by `make_all_generated.sh` contain information on more than one target.  Thus it is necessary to have all input prepared, and to run the script with all targets specified.  The output will be written to the `generated` folder.

The high-level steps are the same for both Linux and Windows:

Modify `make_all_generated.sh` to add your new target to the `syscall_parser.py` arguments (and, for a new Linux ABI, `ABIS` in `linux_prototypes.py`).

If your new target has any system calls that do not return, add a section for your target naming them in the `context_target.json` file.

In `syscall_parser.py`, it may be necessary to add a new architecture and/or OS, and to tweak the type lists and/or their processing to properly convert the types encountered in your new target's prototype file.

## Modifying syscalls2 hand-written code

Modify `syscalls2.h` to declare the new profile's table (`sc2_table_<os>_<arch>`).

Modify `syscalls2.cpp` to add a new profile for your new target, and add code to select it under the appropriate conditions when the plugin is initialized.

Review `syscalls2_info.c` and tweak if necessary to ensure the correct syscalls information file will be loaded for the new target.

And now, finally, rebuild the plugins (`nix build .#plugins`). `meson.build` compiles every `generated/syscall_table_*.cpp` and `generated/dso_info_*.c`, so new generated files need no build change.
