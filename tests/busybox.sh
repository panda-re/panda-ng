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
#   BUSYBOX_NO_BUILD  if set, fetch rehosting/busybox's build from a binary cache only, never
#                 cross-build it (hours); fail at once when no cache has it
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

PANDA_PYTHON=${PANDA_PYTHON:-panda-python}
DL=${DL:-$HOME/.cache/panda-busybox}
OUT=${OUT:-${TMPDIR:-/tmp}/panda-busybox-$(date +%Y%m%d-%H%M%S)}
IMAGES=${IMAGES:-$OUT/images}
export TESTS=${TESTS:-taint taint_mmio taint_errors} JOBS=${JOBS:-4} OUT PANDA_PYTHON
ARCHES=${*:-x86_64 aarch64 armel mipsel mipseb mips64el mips64eb powerpc powerpc64 powerpc64le riscv64 loongarch64}

# A stalled download fails instead of hanging the run.
CURL_LIMITS=(--connect-timeout 30 --max-time 900 --retry 3 --retry-delay 5)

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
  # Keep a powerpc busybox fetched earlier (it is not in the dist).
  if [ -x "$DL/busybox/powerpc/busybox" ] && [ ! -L "$DL/busybox/powerpc" ]; then
    cp -r "$DL/busybox/powerpc" "$DL/busybox.new/"
  fi
  rm -rf "$DL/busybox"
  mv "$DL/busybox.new" "$DL/busybox"
fi
if [[ " $ARCHES " == *" powerpc "* ]] && [ ! -x "$DL/busybox/powerpc/busybox" ]; then
  echo ">>> busybox: Debian powerpc busybox-static"
  t=$(mktemp -d)
  curl -fsSL "${CURL_LIMITS[@]}" -o "$t/bb.deb" "$PPC32_DEB"
  echo "$PPC32_SHA256  $t/bb.deb" | sha256sum -c --quiet
  # A .deb is an ar archive. Python unpacks it: the CI runners have no binutils.
  "$PANDA_PYTHON" -I - "$t/bb.deb" <<'PY'
import os, sys
deb = sys.argv[1]
with open(deb, "rb") as f:
    data = f.read()
assert data[:8] == b"!<arch>\n", f"{deb}: not an ar archive"
off = 8
while off + 60 <= len(data):
    name = os.path.basename(data[off:off + 16].decode().strip().rstrip("/"))
    size = int(data[off + 48:off + 58])
    with open(os.path.join(os.path.dirname(deb), name), "wb") as out:
        out.write(data[off + 60:off + 60 + size])
    off += 60 + size + (size & 1)
PY
  (cd "$t" && tar -xf data.tar.* ./usr/bin/busybox)
  mkdir -p "$DL/busybox/powerpc" && cp "$t/usr/bin/busybox" "$DL/busybox/powerpc/"
  rm -rf "$t"
fi

# shellcheck disable=SC2086
"$PANDA_PYTHON" "$HERE/mkbusybox.py" $ARCHES -o "$IMAGES" --kernels "$DL/kernels" --busybox "$DL/busybox"
# shellcheck disable=SC2046
"$HERE/run.sh" $(for a in $ARCHES; do echo "$IMAGES/busybox-$a.json"; done)
