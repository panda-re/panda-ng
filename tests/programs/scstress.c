/* Workloads for tests/syscall_pressure.py and tests/syscall_skip.py. Argument 1 is the mode,
 * argument 2 a count N (decimal):
 *   futex N:  N threads (at most MAXT) each block in FUTEX_WAIT on one shared word; once all are
 *             counted in and a 200 ms grace has passed, the main thread sets the word and wakes
 *             them all with one FUTEX_WAKE. Each woken thread exits. Exit status 0 once every
 *             thread is gone, 10 + the phase that went wrong otherwise.
 *   getpid N: N getpid calls. Exit status 0 if every one returned SKIPPED (a syscall-trap
 *             consumer skipped it), 1 if none did, 2 if some did.
 * Built by tests/programs/build.sh: freestanding, static, no libc (tests/programs/sys.h). */
#include "sys.h"

#define MAXT 4000
#define STACK 4096
#define SKIPPED 777

static __attribute__((noreturn)) void die(long c)
{
    for (;;) {
        sc(NR_exit_group, c, 0, 0, 0, 0, 0);
    }
}

static char stacks[MAXT][STACK] __attribute__((aligned(16)));
static volatile int tids[MAXT];
static volatile int gate;
static volatile int ready;
static volatile int done;

static void nap(long ns)
{
    long ts[2] = { 0, ns };
    sc(NR_nanosleep, (long)ts, 0, 0, 0, 0, 0);
}

static void waiter(void)
{
    __atomic_add_fetch(&ready, 1, __ATOMIC_SEQ_CST);
    while (!__atomic_load_n(&gate, __ATOMIC_SEQ_CST)) {
        sc(NR_futex, (long)&gate, FUTEX_WAIT, 0, 0, 0, 0);
    }
    __atomic_add_fetch(&done, 1, __ATOMIC_SEQ_CST);
}

static void futex_storm(long n)
{
    if (n < 1 || n > MAXT) {
        die(10);
    }
    for (long i = 0; i < n; i++) {
        tids[i] = 1;
        if (clone_fn(CLONE_THREAD_FLAGS, stacks[i] + STACK, &tids[i], waiter) < 0) {
            die(11);
        }
    }
    for (int k = 0; __atomic_load_n(&ready, __ATOMIC_SEQ_CST) < n; k++) {
        if (k > 6000) {
            die(12);
        }
        nap(10000000);
    }
    nap(200000000);
    __atomic_store_n(&gate, 1, __ATOMIC_SEQ_CST);
    sc(NR_futex, (long)&gate, FUTEX_WAKE, 0x7fffffff, 0, 0, 0);
    for (long i = 0; i < n; i++) {
        int t;
        while ((t = tids[i]) != 0) {
            sc(NR_futex, (long)&tids[i], FUTEX_WAIT, t, 0, 0, 0);
        }
    }
    if (__atomic_load_n(&done, __ATOMIC_SEQ_CST) != n) {
        die(13);
    }
    die(0);
}

static void getpids(long n)
{
    long skipped = 0;
    for (long i = 0; i < n; i++) {
        skipped += sc(NR_getpid, 0, 0, 0, 0, 0, 0) == SKIPPED;
    }
    die(skipped == n ? 0 : skipped == 0 ? 1 : 2);
}

static long number(const char *s)
{
    long n = 0;
    while (*s >= '0' && *s <= '9') {
        n = n * 10 + (*s++ - '0');
    }
    return n;
}

void _start_c(long *sp)
{
    char *mode = sp[0] > 1 ? (char *)sp[2] : "";
    long n = sp[0] > 2 ? number((char *)sp[3]) : 0;

    if (mode[0] == 'f') {
        futex_storm(n);
    } else if (mode[0] == 'g') {
        getpids(n);
    }
    die(2);
}
