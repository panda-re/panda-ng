// The rows of syscalls2's generated tables (sc2_tables.h) and info (syscall_info_t) of one target,
// one line per (profile, number); tests/static/syscalls2_dump.sh builds and runs it. PROFILES and
// NAMES are its generated lists.
#include <cstdio>
#include <cstring>
#include "sc2_tables.h"
#include "syscalls2_info.h"

#define P(n) extern const sc2_table sc2_table_##n; \
    extern "C" { extern syscall_info_t info_##n[]; extern const unsigned info_count_##n; \
                 extern syscall_meta_t meta_##n; }
#include "profiles.inc"
#undef P

static const char *const names[] = {
#define N(n) #n,
#include "names.inc"
#undef N
};

static int bad;

static const sc2_sys *row(const sc2_table &t, uint32_t no)
{
    if (no >= t.base && no - t.base < t.count) {
        return &t.sys[no - t.base];
    }
    for (uint32_t i = 0; i < t.nsparse; i++) {
        if (t.sparse_nr[i] == no) {
            return &t.sparse[i];
        }
    }
    return nullptr;
}

static void line(const char *target, const char *profile, const sc2_table &t,
                 const syscall_info_t *info, unsigned ninfo, uint32_t no)
{
    const sc2_sys *s = row(t, no);
    const syscall_info_t *i = no < ninfo && info[no].name ? &info[no] : nullptr;

    s = s && s->name ? s : nullptr;
    if (!s && !i) {
        return;
    }
    printf("%s %s %u table:", target, profile, no);
    if (s) {
        printf(" %s nargs=%u flags=%u kinds=", names[s->name], s->nargs, s->flags);
        for (unsigned k = 0; k < SC2_MAX_ARGS; k++) {
            if (k < s->nargs || s->kind[k]) {
                printf("%s%02x", k ? "," : "", s->kind[k]);
            }
        }
    } else {
        printf(" -");
    }
    printf(" info:");
    if (i) {
        printf(" no=%d %s nargs=%d noreturn=%d", i->no, i->name, i->nargs, i->noreturn);
        for (int k = 0; k < i->nargs; k++) {
            printf(" (%s %s type=%02x size=%u)", i->argtn[k], i->argn[k], (unsigned)i->argt[k],
                   i->argsz[k]);
        }
    } else {
        printf(" -");
    }
    printf("\n");
    if (s && i && (strcmp(names[s->name], i->name) || s->nargs != i->nargs || (uint32_t)i->no != no)) {
        fprintf(stderr, "%s %s %u: the table and the info differ\n", target, profile, no);
        bad = 1;
    }
}

static void profile(const char *target, const char *name, const sc2_table &t,
                    const syscall_info_t *info, unsigned ninfo, const syscall_meta_t &meta)
{
    if (!t.count && !t.nsparse) {
        return;                     /* not this target's */
    }
    printf("%s %s: base=%u count=%u nsparse=%u fast_slots=%u slots=%u bits=%u max=%u "
           "max_generic=%u max_args=%u info_count=%u\n", target, name, t.base, t.count, t.nsparse,
           t.fast_slots, t.slots, t.bits, meta.max, meta.max_generic, meta.max_args, ninfo);
    uint32_t end = t.base + t.count > ninfo ? t.base + t.count : ninfo;
    for (uint32_t no = 0; no < end; no++) {
        line(target, name, t, info, ninfo, no);
    }
    for (uint32_t i = 0; i < t.nsparse; i++) {
        if (t.sparse_nr[i] >= end) {
            line(target, name, t, info, ninfo, t.sparse_nr[i]);
        }
    }
}

int main(int, char **argv)
{
#define P(n) profile(argv[1], #n, sc2_table_##n, info_##n, info_count_##n, meta_##n);
#include "profiles.inc"
#undef P
    return bad;
}
