# Developing panda-ng

`nix build` builds the engine for every target, then the plugins and pandare2 against the
engine's installed headers. That is the release build, and what CI runs; it starts from scratch
whenever the engine's source or headers change. For working on the engine, the plugins or
pandare2, `tools/dev/dev.sh` keeps an incremental build of all three for a few targets in `.dev/`
at the repository root, and a Python that runs pandare2 from `python/core` on it.

## Build

```sh
tools/dev/dev.sh build --targets x86_64          # first run: import, configure, build
tools/dev/dev.sh build                           # later runs: only what changed
.dev/bin/python3 tests/smoke.py x86_64
```

Every run goes through the same steps, and each does its work only when its inputs changed:

| step | does | when |
|---|---|---|
| `engine` | makes `.dev/qemu/`, a git tree like `engine/scripts/import-series.sh`'s (the tarball, one commit per patch, the `engine/src` overlay) from the import cache (below), configured as the flake configures it; `ninja` builds `libpanda-<arch>-softmmu.so`, the plugin interfaces and the firmware of the chosen targets | always (`ninja` is a no-op when nothing changed). A changed series is taken from the import cache and the tree moved to it, so only files whose content changed are rebuilt; `engine/src` files are copied when their content differs |
| `headers` | libpanda-ng (`tools/libpanda-ng`) generates `panda_{c,cpp,python}_<arch>.h` into `.dev/prefix/include/panda-ng` | when the content of a header in the engine's tree or build changed. Only headers whose output differs are rewritten, so the plugins rebuild only on a real change |
| `h2b` | the taint shadow helpers (`engine/h2b`) | when their sources changed |
| `plugins` | the plugins' meson build in `.dev/plugins`, against `.dev/prefix` | always (`ninja`) |
| `bindings` | pandare2's cffi bindings in `python/core/pandare2/autogen/` | when `panda_python_<arch>.h` or a plugin header they read changed |

Options of `build`:

- `--targets x86_64,aarch64`: the arches to build. Remembered; the first default is the host's.
  Changing the list configures QEMU again, which rebuilds most of the engine.
- `--plugins osi,syscalls2`: build only these plugins (all of `plugins/config.panda` by default).
- step names, to run only those: `tools/dev/dev.sh build plugins bindings`.
- `-j N` (default: the CPUs the process may run on, so `taskset` limits it), `--force-headers`,
  `--no-h2b`.

## ccache

The engine and the plugins compile through ccache: the dev shell's, or the program
`PANDA_DEV_CCACHE` names (`PANDA_DEV_CCACHE=0` for none; without a ccache, the build compiles
directly). Changing it configures the engine and sets up the plugins again. The cache is ccache's
own (`~/.cache/ccache`, its size in `~/.config/ccache/ccache.conf`), shared by every checkout's
build, and `dev.sh` sets these for each build in the environment:

| setting | value | why |
|---|---|---|
| `base_dir` | the directory above the checkout | absolute paths under it become relative to the build directory, the same in every checkout next to this one |
| `hash_dir` | `false` | the build directory is not hashed, so another checkout's build reuses the results; objects keep the compile directory of the build that made them (in a debugger, `directory` or `set substitute-path` maps it) |
| `sloppiness` | `include_file_mtime,include_file_ctime` | QEMU's generated headers and a freshly imported tree are newer than ccache's start-of-compile check otherwise allows, which costs the direct mode |
| `compiler_check` | `content` | the compiler is nix's cc-wrapper, a script that names the real compiler; every file in the store has the same mtime |
| `extra_files_to_hash` | `.dev/ccache-env` | the wrapper adds flags from `NIX_CFLAGS_COMPILE` and the like, which are not on the command line ccache hashes |

`CCACHE_*` variables set by the caller pass through `dev.sh` and win over these. The packages
(`nix build`) never use ccache.

## The import cache

`.dev/qemu` is not imported from the tarball in every checkout. The import cache,
`~/.cache/panda-dev/qemu` (`PANDA_DEV_CACHE=<dir>` puts it in `<dir>/qemu`), holds bare git
repositories, each made once and never changed afterwards:

- `base-<tag>-<hash>.git`: the tarball, one commit, tagged `base-<tag>` (about 65 MB for 11.1.2);
- `series-<hash>.git`: one commit per patch of a series on that base, at `refs/heads/series`,
  borrowing the base's objects (about 10 MB).

A fresh `.dev/qemu` is a checkout of the series commit, with the `engine/src` overlay committed
on top; it borrows the cache's objects (`.git/objects/info/alternates`) and so holds only the
overlay's. An entry is made in a temporary directory under a lock file and renamed into place,
so builds in other checkouts wait for it or use the whole of it. A tree whose entry is gone is
imported again (from a new entry) on the next build.

The tree leaves out the tarball's `roms/` (firmware sources, 720 MB; the build uses the prebuilt
images in `pc-bios/`), and `ninja` decompresses only the chosen targets' EDK2 images (all of
them come to about 300 MB). For x86_64 a `.dev/` is about 0.6 GB.

A fresh `.dev/` of sources another checkout has built compiles nothing: on 96 cores of a 2026
x86_64 server, for x86_64, about 80 s with the import cache warm and 100 s with it empty (the
series applied once), most of it configuring QEMU (about 40 s) and the steps after the engine
(30 s); the engine's build itself is about 8 s.

## Run

`.dev/bin/python3` (also `.dev/bin/panda-python`) is the dev shell's Python with `python/core` on
`PYTHONPATH`, `PANDA_LIB` set to `.dev/prefix/lib` and `PANDA_PLUGIN_DIR` to
`.dev/plugins/plugins` unless the environment already sets them (another engine or plugin
directory then wins). Use it wherever a test wants pandare2's Python:

```sh
PANDA_PYTHON=$PWD/.dev/bin/python3 TESTS="syscalls api" tests/run.sh ~/panda-images/debian-13-x86_64.json
.dev/bin/python3 tests/static/refs.py x86_64
```

(`run.sh` runs each test on a copy of the image; a test run directly writes snapshots into the
image it is given.)

`tools/dev/dev.sh env` prints those variables as shell exports. `tools/dev/dev.sh shell` opens the
dev shell (QEMU's and the plugins' toolchains) with them set, for running
`ninja -C .dev/qemu/build` or a debugger by hand. `tools/dev/dev.sh status` shows what is built,
and `tools/dev/dev.sh clean [engine|plugins]` removes it.

On 8 cores of a 2026 x86_64 server, for x86_64: the first build takes about 4 minutes and
0.6 GB; a run with nothing to do 3 s; a changed engine source file 4 s; a changed engine header
about 40 s (every plugin includes the generated headers); a changed plugin source file 2 s; a
changed patch a few seconds plus what it rebuilds.

## How it relates to the nix build

The steps run in the flake's `dev` shell (`nix develop .#dev`), entered without the caller's
environment, as `nix develop -i` does. `dev.sh` caches the shell's environment in `.dev/env.sh`
and makes it again when `flake.nix`, `flake.lock` or `engine/base.json` changes. The configure
line and the layout of `.dev/prefix` (`lib/`, `include/panda-ng`, `include/panda`,
`share/qemu`) are the flake's (`mkEngine`), with the libraries linked into the build tree rather
than installed. The differences: only the chosen targets are built, the plugins are built with meson's `debug` build
type (`-O0 -g`), and the engine keeps the build tree's RUNPATHs.

`.dev/qemu` is the build's own tree: it is moved to each new series with `git reset --hard`.
Changes to the series are made in a tree of your own and exported with
`engine/scripts/export-series.sh` (the
[engine README](https://github.com/panda-re/panda-ng/blob/main/engine/README.md)); the next
`dev.sh build` picks them up. The full `nix build` stays the check before a pull request.

The Rust bindings (`rust/panda-bindings`) are checked in, not generated from the dev headers:
after an engine header change, `nix run .#regen-rust-bindings` makes them from the nix-built
engine. The Rust plugin (`rust_skeleton`) builds with cargo, against those bindings.

## macOS

The flake has no macOS systems, so on macOS (arm64) `dev.sh` has no dev shell to enter: run
`tools/dev/dev.py` directly, with the dev shell's variables set by hand.

```sh
brew install meson ninja pkgconf glib pixman sqlite nlohmann-json xz gdb
curl -LO https://download.qemu.org/qemu-11.1.2.tar.xz            # engine/base.json's tarball
export PANDA_DEV_QEMU_TARBALL=$PWD/qemu-11.1.2.tar.xz PANDA_DEV_QEMU_VERSION=11.1.2
# A Python with cffi, pycparser, pyyaml, tree-sitter and tree-sitter-c first on PATH, and the
# site-packages of one with cffi, pycparser, tree-sitter and tree-sitter-c for gdb's own Python
# version (gdb -batch -ex 'python import sys; print(sys.version)'):
export PANDA_DEV_GDB_PYTHONPATH=<site-packages>
python3 tools/dev/dev.py build --targets x86_64,aarch64 --no-h2b
.dev/bin/python3 tests/smoke.py x86_64
```

The libraries and plugins are `.dylib`s. gdb cannot read clang's default DWARF 5 from Mach-O
objects, so `dev.py` configures the engine with `-gdwarf-4 -fno-eliminate-unused-debug-types`,
and libpanda-ng reads the engine's types from a dSYM of `libpanda-<arch>-softmmu.dylib` and from
its objects. Cargo (for `rust_skeleton`) is taken from `PATH`.

Not on macOS: KVM (TCG only), the taint H2b helpers (`--no-h2b`; not tried on macOS),
and the release build (`nix build`, the wheel). `tests/static/layout.py` reports cffi layouts
that differ from the compiler's on arm64 macOS: cffi has no 16-byte-aligned type there
(`long double` is 8 bytes), so in pandare2 fields after a 16-byte-aligned member (x86's
`xmm_regs`, arm's vector registers) are at the wrong offsets.
