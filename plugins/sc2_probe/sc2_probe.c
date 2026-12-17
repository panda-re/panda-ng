/*
 * sc2_probe: a test plugin for syscalls2's delivery. mode=check is tests/syscalls2_raw.py's
 * subscriber; the other modes subscribe empty callbacks, to measure what each way of
 * subscribing costs per call:
 *   enter     syscalls2 on_all_sys_enter (no return wanted)
 *   nr        syscalls2 on_all_sys_enter + on_all_sys_return
 *   ret       syscalls2 on_all_sys_return only
 *   ctx       syscalls2 on_all_sys_enter2 + on_all_sys_return2
 *   ret2      syscalls2 on_all_sys_return2 only
 *   eng_entry the engine directly (no syscalls2): x86_64 SYSCALL entries of every number
 *   eng_both  the engine directly: entries and returns of every number
 *   eng_arm   the engine directly: entries of every number, the return of one never made (1000):
 *             the return sites armed, nothing kept
 *   eng_ret   the engine directly: returns of every number, no entries
 *   raw       syscalls2's raw tier: on_all_sys_enter_raw + on_all_sys_return_raw
 *   rawret    syscalls2's raw tier: on_all_sys_return_raw only
 *   check     a test (tests/syscalls2_raw.py): on_all_sys_enter2 + on_all_sys_return2 with the raw
 *             tier alongside; each return2 context is compared with its entry's, and the raw
 *             tier's ENDED, RESTART and CHILD returns are counted; the counts go to out=
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#ifndef PLUGIN_MAIN
#define PLUGIN_MAIN
#endif
#include "panda.h"
#include "panda/syscall-pair.h"
#include "panda/task-locator.h"

#include <stdatomic.h>
#include <string.h>

#include "syscalls2/syscalls_ext_typedefs.h"
#include "syscalls2/syscalls2_info.h"
#include "syscalls2/syscalls2_ext.h"

bool init_plugin(void *);
void uninit_plugin(void *);

static atomic_uint_fast64_t n_enter, n_ret;
static const char *mode;
#if defined(TARGET_X86_64)
static int eng_abi = -1;
#endif

static void e_nr(CPUState *cpu, target_ulong pc, target_ulong no) { n_enter++; }
static void r_nr(CPUState *cpu, target_ulong pc, target_ulong no) { n_ret++; }
static void e_ctx(CPUState *cpu, target_ulong pc, const syscall_info_t *i, const syscall_ctx_t *c)
{
    n_enter++;
}
static void r_ctx(CPUState *cpu, target_ulong pc, const syscall_info_t *i, const syscall_ctx_t *c)
{
    n_ret++;
}
static void e_raw(CPUState *cpu, const PandaSyscallCall *c, int64_t ret, uint32_t flags,
                  const syscall_info_t *info)
{
    n_enter++;
}
static void r_raw(CPUState *cpu, const PandaSyscallCall *c, int64_t ret, uint32_t flags,
                  const syscall_info_t *info)
{
    n_ret++;
}

/* check: the entry contexts by call id (a slot per id modulo CHK_N; one vCPU in the test) */
#define CHK_N 16384
static struct { uint64_t id; syscall_ctx_t ctx; } chk[CHK_N];
static char *out_path;
static uint64_t c_cmp, c_bad, c_noentry, c_ended, c_ended_execve, c_restart, c_child, c_r2_child,
    c_r2_after_end, c_raw_ret, c_raw_bad;
#define ENDED_N 256
static uint64_t ended_ids[ENDED_N];

static bool ctx_same(const syscall_ctx_t *a, const syscall_ctx_t *b)
{
    return a->no == b->no && a->asid == b->asid && a->retaddr == b->retaddr &&
           !memcmp(a->args, b->args, sizeof(a->args)) && a->double_return == b->double_return &&
           a->profile == b->profile;
}
static void e_chk(CPUState *cpu, target_ulong pc, const syscall_info_t *i, const syscall_ctx_t *c)
{
    uint64_t id;
    uint32_t fl;

    if (syscalls2_current_call(cpu, &id, &fl)) {
        chk[id % CHK_N].id = id;
        chk[id % CHK_N].ctx = *c;
    }
}
static void r_chk(CPUState *cpu, target_ulong pc, const syscall_info_t *i, const syscall_ctx_t *c)
{
    uint64_t id;
    uint32_t fl;

    if (!syscalls2_current_call(cpu, &id, &fl)) {
        return;
    }
    for (int k = 0; k < ENDED_N; k++) {
        c_r2_after_end += ended_ids[k] && ended_ids[k] == id;
    }
    c_r2_child += !!(fl & PANDA_SYSCALL_CHILD);
    if (chk[id % CHK_N].id != id) {
        c_noentry++;
        return;
    }
    c_cmp++;
    if (!ctx_same(&chk[id % CHK_N].ctx, c)) {
        if (c_bad++ < 10) {
            fprintf(stderr, "SC2PROBE mismatch id=%lu no=%d asid %lx/%lx retaddr %lx/%lx\n",
                    (unsigned long)id, c->no, (unsigned long)chk[id % CHK_N].ctx.asid,
                    (unsigned long)c->asid, (unsigned long)chk[id % CHK_N].ctx.retaddr,
                    (unsigned long)c->retaddr);
        }
    }
}
static void r_raw_chk(CPUState *cpu, const PandaSyscallCall *c, int64_t ret, uint32_t flags,
                      const syscall_info_t *info)
{
    uint64_t id = 0;
    uint32_t fl = 0;

    c_raw_ret++;
    /* the raw call is the one syscalls2_current_call names, with the same flags */
    c_raw_bad += !syscalls2_current_call(cpu, &id, &fl) || id != c->id || fl != flags;
    if (flags & PANDA_SYSCALL_ENDED) {
        c_ended++;
        c_ended_execve += info && info->name && !strncmp(info->name, "sys_execve", 10);
        ended_ids[c_ended % ENDED_N] = c->id;
    }
    c_restart += !!(flags & PANDA_SYSCALL_RESTART);
    c_child += !!(flags & PANDA_SYSCALL_CHILD);
}

#if defined(TARGET_X86_64)
static void eng_cb(void *ctx, CPUState *cpu, PandaSyscallCall *c, int64_t ret, uint32_t flags)
{
    if (flags & PANDA_SYSCALL_RETURN) {
        n_ret++;
    } else {
        n_enter++;
    }
}
#endif

bool init_plugin(void *self)
{
    panda_arg_list *args = panda_get_args("sc2_probe");
    mode = g_strdup(panda_parse_string_opt(args, "mode", "nr", "enter|nr|ret|ctx|ret2|eng_entry|eng_both"));

    if (!strncmp(mode, "eng_", 4)) {
#if defined(TARGET_X86_64)
        static uint8_t noret[1024 / 8 + 1], ctxr[1024 / 8 + 1], child[1024 / 8 + 1];
        PandaSyscallAbi abi = {0};
        static const uint8_t args6[6] = { 7, 6, 2, 10, 8, 9 };

        panda_require("linux_task");
        noret[60 / 8] |= 1 << (60 % 8); noret[231 / 8] |= 1 << (231 % 8); noret[15 / 8] |= 1 << (15 % 8);
        ctxr[59 / 8] |= 1 << (59 % 8); ctxr[322 / 8] |= 1 << (322 % 8);
        child[56 / 8] |= 1 << 0; child[57 / 8] |= 1 << 1; child[58 / 8] |= 1 << 2;
        child[435 / 8] |= 1 << (435 % 8);
        if (!panda_syscall_consumer(self, eng_cb, NULL, 64)) {
            return false;
        }
        abi.size = sizeof(abi);
        abi.id = 0;
        abi.form = PANDA_SYSCALL_FORM_X86_SYSCALL;
        abi.nbits = 1024;
        abi.nr_reg = 0;
        abi.nr_width = 32;
        abi.ret_reg = 0;
        abi.nargs = 6;
        memcpy(abi.arg_reg, args6, 6);
        abi.err_min = -4095;
        abi.noreturn = noret;
        abi.ctx_replace = ctxr;
        abi.shared_child = child;
        eng_abi = panda_syscall_abi_declare(self, &abi);
        if (eng_abi < 0) {
            return false;
        }
        uint32_t w = (strcmp(mode, "eng_ret") ? PANDA_SYSCALL_WANT_ENTRY : 0) |
                     (!strcmp(mode, "eng_both") || !strcmp(mode, "eng_ret")
                      ? PANDA_SYSCALL_WANT_RETURN : 0);
        for (int64_t n = 0; n <= 1024; n++) {
            panda_syscall_want(eng_abi, n, w);
        }
        if (!strcmp(mode, "eng_arm")) {
            panda_syscall_want(eng_abi, 1000, PANDA_SYSCALL_WANT_ENTRY | PANDA_SYSCALL_WANT_RETURN);
        }
        return true;
#else
        return false;
#endif
    }
    if (!strcmp(mode, "raw")) {
        PPP_REG_CB("syscalls2", on_all_sys_enter_raw, e_raw);
    }
    if (!strcmp(mode, "raw") || !strcmp(mode, "rawret")) {
        PPP_REG_CB("syscalls2", on_all_sys_return_raw, r_raw);
    }
    if (!strcmp(mode, "check")) {
        out_path = g_strdup(panda_parse_string_opt(args, "out", "", "check: where the counts go"));
        if (!init_syscalls2_api()) {
            return false;
        }
        PPP_REG_CB("syscalls2", on_all_sys_enter2, e_chk);
        PPP_REG_CB("syscalls2", on_all_sys_return2, r_chk);
        PPP_REG_CB("syscalls2", on_all_sys_return_raw, r_raw_chk);
    }
    if (!strcmp(mode, "enter") || !strcmp(mode, "nr")) {
        PPP_REG_CB("syscalls2", on_all_sys_enter, e_nr);
    }
    if (!strcmp(mode, "ret") || !strcmp(mode, "nr")) {
        PPP_REG_CB("syscalls2", on_all_sys_return, r_nr);
    }
    if (!strcmp(mode, "ctx")) {
        PPP_REG_CB("syscalls2", on_all_sys_enter2, e_ctx);
    }
    if (!strcmp(mode, "ret2") || !strcmp(mode, "ctx")) {
        PPP_REG_CB("syscalls2", on_all_sys_return2, r_ctx);
    }
    return true;
}

void uninit_plugin(void *self)
{
    PandaSyscallStats s;

    panda_syscall_stats(&s);
    fprintf(stderr, "SC2PROBE mode=%s enter=%lu ret=%lu | engine entries=%lu kept=%lu paired=%lu "
            "evicted=%lu not_kept=%lu misses=%lu resolves=%lu pending=%lu\n", mode,
            (unsigned long)n_enter, (unsigned long)n_ret, (unsigned long)s.entries,
            (unsigned long)s.kept, (unsigned long)s.paired, (unsigned long)s.evicted,
            (unsigned long)s.not_kept, (unsigned long)s.misses, (unsigned long)s.resolves,
            (unsigned long)s.pending);
    if (!strncmp(mode, "eng_", 4)) {
        panda_syscall_consumer_release(self);
    }
    if (!strcmp(mode, "check")) {
        PPP_REMOVE_CB("syscalls2", on_all_sys_enter2, e_chk);
        PPP_REMOVE_CB("syscalls2", on_all_sys_return2, r_chk);
        PPP_REMOVE_CB("syscalls2", on_all_sys_return_raw, r_raw_chk);
        FILE *f = out_path && *out_path ? fopen(out_path, "w") : NULL;
        if (f) {
            fprintf(f, "{\"cmp\": %lu, \"bad\": %lu, \"noentry\": %lu, \"ended\": %lu, "
                    "\"ended_execve\": %lu, \"restart\": %lu, \"child\": %lu, \"r2_child\": %lu, "
                    "\"r2_after_end\": %lu, \"raw_ret\": %lu, \"raw_bad\": %lu}\n",
                    (unsigned long)c_cmp, (unsigned long)c_bad, (unsigned long)c_noentry,
                    (unsigned long)c_ended, (unsigned long)c_ended_execve, (unsigned long)c_restart,
                    (unsigned long)c_child, (unsigned long)c_r2_child, (unsigned long)c_r2_after_end,
                    (unsigned long)c_raw_ret, (unsigned long)c_raw_bad);
            fclose(f);
        }
    }
}
