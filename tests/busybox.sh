#!/usr/bin/env bash
# Taint, and the record/replay under it, on every arch: small busybox guests (tests/mkbusybox.py)
# built with the PANDA under test, then TESTS through tests/run.sh. About a minute for all of them
# on 4 cores, after a 330 MB download (cached in DL).
#
#   nix build .#python -o result-python
#   PANDA_PYTHON=$PWD/result-python/bin/python3 tests/busybox.sh [arch...]
#
# Environment:
#   PANDA_PYTHON  Python with pandare2 (default: panda-python from PATH)
#   DL            downloads: linux_builder's kernels, rehosting/busybox (default ~/.cache/panda-busybox)
#   IMAGES        where the images are built (default $OUT/images)
#   TESTS         default "taint taint_mmio taint_errors"
#   BUSYBOX_NO_BUILD  if set, fetch rehosting/busybox's build and the flake's guest-riscv32 from a
#                 binary cache only, never cross-build them (hours); fail at once when no cache has them
#   OUT, JOBS     as for run.sh (JOBS default 4)
# Arches: default all of mkbusybox's.
#
# PANDA_TEST = None   # a runner
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# engine/tests/guest/prepare.sh's pins
LB_VERSION=v4.0.1
BUSYBOX_REV=eeba468aa
# rehosting/busybox has no 32-bit powerpc; Debian's port does
PPC32_DEB=http://ftp.ports.debian.org/debian-ports/pool-powerpc/main/b/busybox/busybox-static_1.38.0-3_powerpc.deb
PPC32_SHA256=a0326ff75b3aaa94b0a5e3edec8a7160230a622dab9723ec41cc4c49b6c60d3f
# i386 (not in the default arches): neither linux_builder nor rehosting/busybox builds it. Debian 12's
# 686 kernel (SMP, no PAE), the modules for the disk, its ISF (dwarf2json, from the 760 MB debug
# package) and busybox-static, into $DL/kernels/debian-6.1 and $DL/busybox/i386.
I386_POOL=https://deb.debian.org/debian/pool/main
I386_KVER=6.1.0-50-686
I386_KERNEL_DEB=l/linux/linux-image-6.1.0-50-686-unsigned_6.1.176-1_i386.deb
I386_KERNEL_SHA256=66da497253e9515b8101b7c94cf06a44574e63891cb29a323cf597de069e81d0
I386_DBG_DEB=l/linux/linux-image-6.1.0-50-686-dbg_6.1.176-1_i386.deb
I386_DBG_SHA256=4625e3cd446ff2ade7776492bfdecd60b2fb6a72b8b99a97e04f0e472dfeeb84
I386_BUSYBOX_DEB=b/busybox/busybox-static_1.35.0-4+deb12u1+b1_i386.deb
I386_BUSYBOX_SHA256=725ef9e6fbac4ab79b353165b05005e8c140d6e42177ebbc202ff1e13ded8b7c

PANDA_PYTHON=${PANDA_PYTHON:-panda-python}
DL=${DL:-$HOME/.cache/panda-busybox}
OUT=${OUT:-${TMPDIR:-/tmp}/panda-busybox-$(date +%Y%m%d-%H%M%S)}
IMAGES=${IMAGES:-$OUT/images}
export TESTS=${TESTS:-taint taint_mmio taint_errors} JOBS=${JOBS:-4} OUT PANDA_PYTHON
ARCHES=${*:-x86_64 aarch64 armel mipsel mipseb mips64el mips64eb powerpc powerpc64 powerpc64le riscv32 riscv64 loongarch64}

# A stalled download fails instead of hanging the run.
CURL_LIMITS=(--connect-timeout 30 --max-time 900 --retry 3 --retry-delay 5)

# fetch_deb <url> <sha256> <dir> <member>...: unpack members of a Debian package's data.tar into dir.
# A .deb is an ar archive. Python unpacks it: the CI runners have no binutils.
fetch_deb() {
  local url=$1 sha=$2 dest=$3 t
  shift 3
  t=$(mktemp -d)
  curl -fsSL "${CURL_LIMITS[@]}" -o "$t/pkg.deb" "$url"
  echo "$sha  $t/pkg.deb" | sha256sum -c --quiet
  "$PANDA_PYTHON" -I - "$t/pkg.deb" <<'PY'
import os, sys
deb = sys.argv[1]
with open(deb, "rb") as f:
    assert f.read(8) == b"!<arch>\n", f"{deb}: not an ar archive"
    while header := f.read(60):
        name = os.path.basename(header[:16].decode().strip().rstrip("/"))
        size = int(header[48:58])
        with open(os.path.join(os.path.dirname(deb), name), "wb") as out:
            out.write(f.read(size))
        f.read(size & 1)
PY
  rm "$t/pkg.deb"
  mkdir -p "$dest"
  tar -xf "$t"/data.tar.* -C "$dest" "$@"
  rm -rf "$t"
}

mkdir -p "$DL" "$IMAGES"
if [ ! -d "$DL/kernels/6.13" ]; then
  echo ">>> kernels: linux_builder $LB_VERSION"
  curl -fsSL "${CURL_LIMITS[@]}" "https://github.com/rehosting/linux_builder/releases/download/$LB_VERSION/kernels-latest.tar.gz" |
    tar -xz -C "$DL" kernels/6.13
fi
# $DL/busybox holds copies, not links into /nix/store: a restored CI cache of links on a fresh
# runner points nowhere, and needs the binary cache to still have the build.
if [ ! -x "$DL/busybox/x86_64/busybox" ] || [ -L "$DL/busybox/x86_64" ]; then
  echo ">>> busybox: rehosting/busybox $BUSYBOX_REV"
  nix_flags=()
  # Cross-building it takes hours: in CI, only fetch it from a binary cache, and fail at once if
  # no cache has it.
  if [ -n "${BUSYBOX_NO_BUILD:-}" ]; then nix_flags=(--max-jobs 0); fi
  if ! dist=$(nix build --no-link --print-out-paths "${nix_flags[@]}" \
      "github:rehosting/busybox/$BUSYBOX_REV#dist"); then
    if [ -n "${BUSYBOX_NO_BUILD:-}" ]; then
      echo "busybox.sh: github:rehosting/busybox/$BUSYBOX_REV#dist is in no binary cache, and" \
        "BUSYBOX_NO_BUILD is set: build it once where cross-building is affordable (CI's" \
        "busybox-dist job), then run this again" >&2
    fi
    exit 1
  fi
  rm -rf "$DL/busybox-dist" "$DL/busybox.new"
  mkdir -p "$DL/busybox.new"
  cp -rL "$dist"/. "$DL/busybox.new/"
  chmod -R u+w "$DL/busybox.new"
  # Keep the powerpc, i386 and riscv32 busyboxes made or fetched earlier (they are not in the dist).
  for a in powerpc i386 riscv32; do
    if [ -x "$DL/busybox/$a/busybox" ] && [ ! -L "$DL/busybox/$a" ]; then
      cp -r "$DL/busybox/$a" "$DL/busybox.new/"
    fi
  done
  rm -rf "$DL/busybox"
  mv "$DL/busybox.new" "$DL/busybox"
fi
if [[ " $ARCHES " == *" powerpc "* ]] && [ ! -x "$DL/busybox/powerpc/busybox" ]; then
  echo ">>> busybox: Debian powerpc busybox-static"
  t=$(mktemp -d)
  fetch_deb "$PPC32_DEB" "$PPC32_SHA256" "$t" ./usr/bin/busybox
  mkdir -p "$DL/busybox/powerpc" && cp "$t/usr/bin/busybox" "$DL/busybox/powerpc/"
  rm -rf "$t"
fi
K386=$DL/kernels/debian-6.1
if [[ " $ARCHES " == *" i386 "* ]] && [ ! -f "$K386/cosi.i386.json.xz" ]; then
  echo ">>> i386: Debian 12's $I386_KVER kernel, its modules and ISF, and busybox-static"
  t=$(mktemp -d)
  fetch_deb "$I386_POOL/$I386_BUSYBOX_DEB" "$I386_BUSYBOX_SHA256" "$t" ./bin/busybox
  mkdir -p "$DL/busybox/i386" && cp "$t/bin/busybox" "$DL/busybox/i386/"
  # mkbusybox.py's MODULES: the virtio disk and ext4 (as ext2), which the 686 kernel builds as modules
  mods=(drivers/virtio/virtio drivers/virtio/virtio_ring drivers/virtio/virtio_pci_legacy_dev
        drivers/virtio/virtio_pci_modern_dev drivers/virtio/virtio_pci drivers/block/virtio_blk
        lib/crc16 crypto/crc32c_generic fs/mbcache fs/jbd2/jbd2 fs/ext4/ext4)
  members=("./boot/vmlinuz-$I386_KVER")
  for m in "${mods[@]}"; do members+=("./lib/modules/$I386_KVER/kernel/$m.ko"); done
  fetch_deb "$I386_POOL/$I386_KERNEL_DEB" "$I386_KERNEL_SHA256" "$t" "${members[@]}"
  rm -rf "$K386" && mkdir -p "$K386/modules"
  cp "$t/boot/vmlinuz-$I386_KVER" "$K386/bzImage.i386"
  for m in "${mods[@]}"; do cp "$t/lib/modules/$I386_KVER/kernel/$m.ko" "$K386/modules/"; done
  fetch_deb "$I386_POOL/$I386_DBG_DEB" "$I386_DBG_SHA256" "$t" "./usr/lib/debug/boot/vmlinux-$I386_KVER"
  if command -v dwarf2json >/dev/null; then d2j=(dwarf2json)
  else d2j=(nix shell --inputs-from "$HERE/.." nixpkgs#dwarf2json -c dwarf2json); fi
  "${d2j[@]}" linux --elf "$t/usr/lib/debug/boot/vmlinux-$I386_KVER" | xz -T0 > "$K386/cosi.i386.json.xz.new"
  mv "$K386/cosi.i386.json.xz.new" "$K386/cosi.i386.json.xz"
  rm -rf "$t"
fi

# linux_builder has no riscv32 kernel and rehosting/busybox no riscv32 busybox: the flake's
# guest-riscv32 builds both (and the kernel's ISF). Its cross gcc takes about an hour: with
# BUSYBOX_NO_BUILD, only fetch it from a binary cache (CI's busybox-dist job keeps it in pandare).
if [[ " $ARCHES " == *" riscv32 "* ]] && { [ ! -e "$DL/kernels/6.13/Image.riscv32" ] ||
    [ ! -x "$DL/busybox/riscv32/busybox" ]; }; then
  echo ">>> riscv32: the flake's guest-riscv32"
  nix_flags=()
  if [ -n "${BUSYBOX_NO_BUILD:-}" ]; then nix_flags=(--max-jobs 0); fi
  if ! g=$(nix build --no-link --print-out-paths "${nix_flags[@]}" "$HERE/..#guest-riscv32"); then
    if [ -n "${BUSYBOX_NO_BUILD:-}" ]; then
      echo "busybox.sh: .#guest-riscv32 is in no binary cache, and BUSYBOX_NO_BUILD is set: build" \
        "it once where cross-building is affordable (CI's busybox-dist job), then run this again" >&2
    fi
    exit 1
  fi
  cp -L "$g"/kernels/6.13/*.riscv32* "$DL/kernels/6.13/"
  mkdir -p "$DL/busybox/riscv32" && cp -L "$g/busybox/riscv32/busybox" "$DL/busybox/riscv32/"
  chmod -R u+w "$DL/kernels/6.13" "$DL/busybox/riscv32"
fi

# linux_builder's mipsel/mipseb kernels are MIPS32 release 1 (one CPU). A machine with several
# vCPUs boots the SMP kernel beside one (vmlinux.mipsel_smp; tests/testmachine.py): the flake's
# kernels-mips-smp builds them from linux_builder's source (about half an hour; with
# BUSYBOX_NO_BUILD, only from a binary cache: the weekly kernels.yml workflow keeps them in
# pandare).
# Without them, those machines boot one CPU and their --smp tests skip.
mips_smp=()
for a in mipsel mipseb; do
  if [[ " $ARCHES " == *" $a "* ]] && [ ! -e "$DL/kernels/6.13/vmlinux.${a}_smp" ]; then mips_smp+=("$a"); fi
done
if [ ${#mips_smp[@]} -gt 0 ]; then
  echo ">>> ${mips_smp[*]}: the flake's kernels-mips-smp"
  nix_flags=()
  if [ -n "${BUSYBOX_NO_BUILD:-}" ]; then nix_flags=(--max-jobs 0); fi
  if g=$(nix build --no-link --print-out-paths "${nix_flags[@]}" "$HERE/..#kernels-mips-smp"); then
    for a in "${mips_smp[@]}"; do cp -L "$g"/kernels/6.13/*."${a}_smp"* "$DL/kernels/6.13/"; done
    chmod -R u+w "$DL/kernels/6.13"
  else
    echo "busybox.sh: no .#kernels-mips-smp (with BUSYBOX_NO_BUILD: in no binary cache): the" \
      "32-bit MIPS machines boot one CPU" >&2
  fi
fi

# hooks builds tests/hooks_c.c on the host, and the CI runners have no C compiler: the flake's
# nixpkgs has one (in the public binary cache).
case " $TESTS " in *" hooks "*)
  if ! command -v cc >/dev/null; then
    echo ">>> cc: nixpkgs#stdenv.cc"
    cc_out=$(nix build --no-link --print-out-paths --inputs-from "$HERE/.." 'nixpkgs#stdenv.cc^out')
    export PATH="$cc_out/bin:$PATH"
  fi
esac

# shellcheck disable=SC2086
"$PANDA_PYTHON" "$HERE/mkbusybox.py" $ARCHES -o "$IMAGES" --kernels "$DL/kernels" --busybox "$DL/busybox"
# shellcheck disable=SC2046
"$HERE/run.sh" $(for a in $ARCHES; do echo "$IMAGES/busybox-$a.json"; done)
