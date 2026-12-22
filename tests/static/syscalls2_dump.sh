#!/usr/bin/env bash
# Every row of syscalls2's generated tables and syscall_info_t arrays, as text, for each of the 13
# targets: the profiles the target's TARGET_* macros select, and per (profile, number) the name,
# argument count, flags, argument kinds and all of its syscall_info_t. To compare two versions of
# the generator or its inputs, run it on both and diff the outputs. Fails if a row's table and info
# disagree on the name, number or argument count. No engine build or guest needed.
#
#   tests/static/syscalls2_dump.sh <output file> [<target>...]
#
# PANDA_TEST = dict(area="syscalls", tier="static", needs=["cc", "c++"], args=["{work}/dump.txt"],
#      env={"PANDA_SOURCE": "{repo}"})
set -euo pipefail
root=${PANDA_SOURCE:-$(cd "$(dirname "$0")/../.." && pwd)}
out=$(realpath -m "$1")
shift
d=$root/plugins/syscalls2
t=$root/tests/static/syscalls2
w=$(mktemp -d)
trap 'rm -rf "$w"' EXIT

declare -A macros=(
    [x86_64]="I386 X86_64" [i386]="I386" [arm]="ARM" [aarch64]="ARM AARCH64"
    [mips]="MIPS" [mipsel]="MIPS" [mips64]="MIPS MIPS64" [mips64el]="MIPS MIPS64"
    [ppc]="PPC" [ppc64]="PPC PPC64" [riscv32]="RISCV RISCV32" [riscv64]="RISCV RISCV64"
    [loongarch64]="LOONGARCH LOONGARCH64")
[ "$#" -gt 0 ] || set -- $(printf '%s\n' "${!macros[@]}" | LC_ALL=C sort)

profiles=$(cd "$d/generated" && ls syscall_table_*.cpp | sed 's/^syscall_table_//; s/\.cpp$//' | LC_ALL=C sort)
for p in $profiles; do echo "P($p)"; done > "$w/profiles.inc"
sed -n 's/^[[:space:]]*SC2_N_\([A-Za-z0-9_]*\),.*/N(\1)/p' "$d/generated/syscall_names.h" > "$w/names.inc"

# The info does not depend on the target: one object per profile, its symbols renamed apart.
for p in $profiles; do
    printf '#include "%s"\nconst unsigned info_count_%s = sizeof(info_%s) / sizeof(info_%s[0]);\n' \
        "$d/generated/dso_info_$p.c" "$p" "$p" "$p" > "$w/info_$p.c"
    "${CC:-cc}" -c -D__syscall_info_a="info_$p" -D__syscall_meta="meta_$p" \
        "$w/info_$p.c" -o "$w/info_$p.o"
done

: > "$out"
for target; do
    defs=()
    for m in ${macros[$target]}; do defs+=("-DTARGET_$m"); done
    "${CXX:-c++}" -std=c++17 "${defs[@]}" -I"$w" -I"$t/include" -I"$root/include" \
        -I"$root/engine/src/include" -I"$d" "$t/dump.cpp" "$d"/generated/syscall_table_*.cpp \
        "$w"/info_*.o -o "$w/dump"
    "$w/dump" "$target" >> "$out"
done
echo "$(grep -vc ': base=' "$out") rows of $# targets in $out"
