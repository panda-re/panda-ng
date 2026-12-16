# Builds inject_target.c (tests/inject.py's guest program) into inject_programs.py, or with
# "pagein", pagein.c (tests/inject_pagein.py's) into pagein_programs.py: static musl ELFs from
# zig cc (nixpkgs), gzipped and base64-encoded, one per arch (thumb: the arm build in Thumb-2).
set -e
cd "$(dirname "$0")"
src=inject_target.c out=inject_programs.py
[ "${1:-}" = pagein ] && src=pagein.c out=pagein_programs.py
zig=$(nix build --no-link --print-out-paths --max-jobs 1 nixpkgs#zig)/bin/zig
zc=$(mktemp -d); export ZIG_GLOBAL_CACHE_DIR=$zc ZIG_LOCAL_CACHE_DIR=$zc
specs="x86_64:x86_64-linux-musl i386:x86-linux-musl aarch64:aarch64-linux-musl
riscv32:riscv32-linux-musl riscv64:riscv64-linux-musl arm:arm-linux-musleabi thumb:arm-linux-musleabi
mipsel:mipsel-linux-musleabi mips:mips-linux-musleabi mips64el:mips64el-linux-muslabi64
mips64:mips64-linux-muslabi64 ppc:powerpc-linux-musleabi ppc64:powerpc64-linux-musl
ppc64le:powerpc64le-linux-musl loongarch64:loongarch64-linux-musl"
{
  echo '"""Built from '$src' by build_inject.sh (static, musl): zig cc -target <triple> -Os -s'
  echo '-static, per arch:'
  echo "$specs" | tr ' ' '\n' | sed 's/:/: /; s/^/    /'
  echo '(thumb: arm-linux-musleabi with -mthumb -mcpu=cortex_a7). Base64 of the gzipped ELFs."""'
  echo 'PROGRAMS = {'
} > $out.tmp
tmp=$(mktemp -d)
for spec in $specs; do
  a=${spec%%:*} t=${spec#*:} flags=
  case $a in thumb) flags="-mthumb -mcpu=cortex_a7";; arm) flags="-marm";; i386) flags="-fno-pie -no-pie";; esac
  $zig cc -target $t -Os -s -static $flags $src -o $tmp/$a
  echo "    \"$a\": \"$(gzip -9n < $tmp/$a | base64 -w0)\"," >> $out.tmp
done
echo '}' >> $out.tmp
mv $out.tmp $out
rm -rf $tmp $zc
