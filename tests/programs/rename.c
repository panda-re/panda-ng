/* tests/proc_rename.py's guest program: a process that renames itself without an exec.
 * Arguments: the mode and the new name.
 *   c NAME: writes NAME to /proc/self/comm (the process's own name);
 *   p NAME: prctl(PR_SET_NAME, NAME);
 *   t NAME: starts a thread, which names itself NAME with prctl (a thread's name, not the
 *           process's).
 * Before and after, it naps (20 times 5 ms each side), so that it is switched out and in under
 * each name; then it exits 0 (exit_group).
 * Built by tests/programs/build.sh: freestanding, static, no libc (tests/programs/sys.h). */
#include "sys.h"

#if defined(__x86_64__)
#define NR_prctl 157
#elif defined(__aarch64__) || defined(__riscv) || defined(__loongarch64)
#define NR_prctl 167
#elif defined(__arm__) || defined(__i386__)
#define NR_prctl 172
#elif defined(__mips__) && _MIPS_SIM == _ABI64
#define NR_prctl 5153
#elif defined(__mips__)
#define NR_prctl 4192
#elif defined(__powerpc__)
#define NR_prctl 171
#endif
#define PR_SET_NAME 15

static __attribute__((noreturn)) void die(long c)
{
    for (;;) {
        sc(NR_exit_group, c, 0, 0, 0, 0, 0);
    }
}

static void nap(long ms)
{
    long ts[2] = { ms / 1000, (ms % 1000) * 1000000 };
    sc(NR_nanosleep, (long)ts, 0, 0, 0, 0, 0);
}

static void naps(void)
{
    for (int i = 0; i < 20; i++) {
        nap(5);
    }
}

static char *new_name;
static volatile int renamed;

static void thread_rename(void)
{
    sc(NR_prctl, PR_SET_NAME, (long)new_name, 0, 0, 0, 0);
    renamed = 1;
    naps();
}

void _start_c(long *sp)
{
    static char stack[16384] __attribute__((aligned(16)));
    static volatile int tid;
    char *mode = sp[0] > 2 ? (char *)sp[2] : "";
    long fd;

    if (sp[0] < 3) {
        die(2);
    }
    new_name = (char *)sp[3];
    naps();
    switch (mode[0]) {
    case 'c':
        fd = sc(NR_openat, AT_FDCWD, (long)"/proc/self/comm", O_WRONLY, 0, 0, 0);
        if (fd < 0 || sc(NR_write, fd, (long)new_name, str_len(new_name), 0, 0, 0) < 0) {
            die(3);
        }
        sc(NR_close, fd, 0, 0, 0, 0, 0);
        break;
    case 'p':
        if (sc(NR_prctl, PR_SET_NAME, (long)new_name, 0, 0, 0, 0) < 0) {
            die(4);
        }
        break;
    case 't':
        tid = 1;
        if (clone_fn(CLONE_THREAD_FLAGS, stack + sizeof(stack), &tid, thread_rename) < 0) {
            die(5);
        }
        while (!renamed) {
            nap(5);
        }
        break;
    default:
        die(2);
    }
    naps();
    die(0);
}
