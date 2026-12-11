/*
 * scwatch: a minimal C consumer of the engine's syscall API, for the Ir perf gate
 * (tests/perf/ir). It is loaded as a TCG plugin (-plugin libscwatch.so,...) so that stock QEMU
 * and the engine run the same command line and the same guest; the engine's API is resolved at
 * load time from the process (the launcher loads libpanda-<arch>-softmmu.so RTLD_GLOBAL). It
 * registers no TCG callbacks of its own.
 *
 * Arguments:
 *   watch=none|all|N   which numbers of the target's native Linux ABI (x86_64 SYSCALL, AArch64
 *                      SVC) to watch; none declares the ABI and wants nothing (default none)
 *   ret=on|off|dropped also want the returns of the watched numbers (default on); dropped
 *                      wants them and then entries only, so that the engine has translated
 *                      return sites with no return wanted
 *
 * The callback counts entries and returns (relaxed atomics) and does nothing else, so a run
 * measures the engine's trap, decode, pairing and dispatch plus a consumer's least work. Calls
 * are paired under the call key (no task key is declared). At exit it prints
 *   SCWATCH watch=W ret=R entries=E returns=N
 * to stderr. Loading fails (exit 1 from QEMU) if the engine API is missing or refuses.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <qemu-plugin.h>
#include <panda/syscall-pair.h>

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;

#define NBITS 1024

static uint64_t n_entries, n_returns;
static char watch_arg[32] = "none";
static bool want_ret = true, ret_dropped;
static int owner_tag;

static bool (*p_consumer)(void *, PandaSyscallFn, void *, uint32_t);
static int (*p_declare)(void *, const PandaSyscallAbi *);
static void (*p_want)(int, int64_t, uint32_t);

static void on_call(void *ctx, struct CPUState *cpu, PandaSyscallCall *call, int64_t ret,
                    uint32_t flags)
{
    __atomic_add_fetch((flags & PANDA_SYSCALL_RETURN) ? &n_returns : &n_entries, 1,
                       __ATOMIC_RELAXED);
}

static void at_exit(void *p)
{
    fprintf(stderr, "SCWATCH watch=%s ret=%s entries=%" PRIu64 " returns=%" PRIu64 "\n",
            watch_arg, ret_dropped ? "dropped" : want_ret ? "on" : "off", __atomic_load_n(&n_entries, __ATOMIC_RELAXED),
            __atomic_load_n(&n_returns, __ATOMIC_RELAXED));
}

static void set_bit(uint8_t *s, unsigned n)
{
    s[n / 8] |= 1u << (n % 8);
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id, const qemu_info_t *info,
                                           int argc, char **argv)
{
    static uint8_t noreturn[NBITS / 8 + 1], ctx_replace[NBITS / 8 + 1],
        shared_child[NBITS / 8 + 1];
    PandaSyscallAbi abi = { 0 };
    uint32_t want;
    int h;

    for (int i = 0; i < argc; i++) {
        if (!strncmp(argv[i], "watch=", 6)) {
            snprintf(watch_arg, sizeof(watch_arg), "%s", argv[i] + 6);
        } else if (!strcmp(argv[i], "ret=off")) {
            want_ret = false;
        } else if (!strcmp(argv[i], "ret=on")) {
            want_ret = true;
        } else if (!strcmp(argv[i], "ret=dropped")) {
            want_ret = true;
            ret_dropped = true;
        } else {
            fprintf(stderr, "scwatch: unknown argument %s\n", argv[i]);
            return -1;
        }
    }
    p_consumer = dlsym(RTLD_DEFAULT, "panda_syscall_consumer");
    p_declare = dlsym(RTLD_DEFAULT, "panda_syscall_abi_declare");
    p_want = dlsym(RTLD_DEFAULT, "panda_syscall_want");
    if (!p_consumer || !p_declare || !p_want) {
        fprintf(stderr, "scwatch: no engine syscall API in this QEMU\n");
        return -1;
    }

    abi.size = sizeof(abi);
    abi.nbits = NBITS;
    abi.nr_width = 32;
    abi.nargs = 6;
    abi.err_min = -4095;
    if (!strcmp(info->target_name, "x86_64")) {
        static const uint8_t args[6] = { 7, 6, 2, 10, 8, 9 };
        abi.form = PANDA_SYSCALL_FORM_X86_SYSCALL;
        abi.nr_reg = 0;
        abi.ret_reg = 0;
        memcpy(abi.arg_reg, args, 6);
        set_bit(noreturn, 60); set_bit(noreturn, 231); set_bit(noreturn, 15);
        set_bit(ctx_replace, 59); set_bit(ctx_replace, 322);
        set_bit(shared_child, 56); set_bit(shared_child, 57); set_bit(shared_child, 58);
        set_bit(shared_child, 435);
    } else if (!strcmp(info->target_name, "aarch64")) {
        abi.form = PANDA_SYSCALL_FORM_A64_SVC;
        abi.nr_reg = 8;
        abi.ret_reg = 0;
        for (int i = 0; i < 6; i++) {
            abi.arg_reg[i] = i;
        }
        set_bit(noreturn, 93); set_bit(noreturn, 94); set_bit(noreturn, 139);
        set_bit(ctx_replace, 221); set_bit(ctx_replace, 281);
        set_bit(shared_child, 220); set_bit(shared_child, 435);
    } else {
        fprintf(stderr, "scwatch: target %s not supported\n", info->target_name);
        return -1;
    }
    abi.noreturn = noreturn;
    abi.ctx_replace = ctx_replace;
    abi.shared_child = shared_child;

    if (!p_consumer(&owner_tag, on_call, NULL, 0)) {
        fprintf(stderr, "scwatch: the engine refused the consumer (not TCG, or taken)\n");
        return -1;
    }
    h = p_declare(&owner_tag, &abi);
    if (h < 0) {
        fprintf(stderr, "scwatch: the engine refused the ABI\n");
        return -1;
    }
    want = PANDA_SYSCALL_WANT_ENTRY | (want_ret ? PANDA_SYSCALL_WANT_RETURN : 0);
    if (!strcmp(watch_arg, "all")) {
        for (int64_t n = 0; n <= NBITS; n++) {
            p_want(h, n, want);
        }
    } else if (strcmp(watch_arg, "none")) {
        char *end;
        long n = strtol(watch_arg, &end, 0);
        if (*end || n < 0 || n >= NBITS) {
            fprintf(stderr, "scwatch: bad watch=%s\n", watch_arg);
            return -1;
        }
        p_want(h, n, want);
        if (ret_dropped) {
            p_want(h, n, PANDA_SYSCALL_WANT_ENTRY);
        }
    }
    qemu_plugin_register_atexit_cb(id, at_exit, NULL);
    return 0;
}
