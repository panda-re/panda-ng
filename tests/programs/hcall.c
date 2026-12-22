/* The guest of tests/hypercall_accel.py, as /init: makes the hypercalls the host asks for and
 * reports what each left in the guest's registers. It asks with hypercall (MAGIC_NEXT, OP_NEXT,
 * req, ret, reg): ret and reg are the last command's results, and the host writes the next
 * command to req and answers its code:
 *   CALL   one hypercall (magic, op, a, b, c). ret: the return register after it; reg: another
 *          register (x86_64 rbx, aarch64 x3; elsewhere 0)
 *   LOOP   n hypercalls (magic, op, i). ret: how many did not leave c in the return register
 *   SMP    n hypercalls (magic, op, thread, i) from each of two threads, on CPUs 0 and 1 at once.
 *          ret: how many did not answer thread * n + i + 1; reg: how many were made
 *   MEM    ret: the address of a long; reg: its value (at first MEM_INIT)
 * Built by tests/programs/build.sh: freestanding, static, no libc. */
static long hc_magic;
#define MAGIC_AGENT hc_magic
#include "sys.h"

enum { MAGIC_NEXT = 0x50416778, OP_NEXT = 1 };
enum { CALL = 1, LOOP = 2, SMP = 3, MEM = 4, MEM_INIT = 0x1122334 };

static volatile u64 req[8] __attribute__((aligned(4096)));  /* magic, op, a, b, c, n */
static volatile long mem = MEM_INIT;

#if defined(__x86_64__)
static long hc_reg(long magic, long op, long a, long b, long c, long *reg)
{
    register long r10 __asm__("r10") = b, r8 __asm__("r8") = c;
    long ret = magic, rbx = 0;
    __asm__ volatile("out %%eax, $0x88" : "+a"(ret), "+b"(rbx) : "D"(magic), "S"(op), "d"(a),
                     "r"(r10), "r"(r8) : "memory");
    *reg = rbx;
    return ret;
}
#elif defined(__aarch64__)
static long hc_reg(long magic, long op, long a, long b, long c, long *reg)
{
    register long x8 __asm__("x8") = magic, x0 __asm__("x0") = magic, x1 __asm__("x1") = op;
    register long x2 __asm__("x2") = a, x3 __asm__("x3") = b, x4 __asm__("x4") = c;
    __asm__ volatile(".inst 0xd500501f" : "+r"(x0), "+r"(x3) : "r"(x8), "r"(x1), "r"(x2), "r"(x4)
                     : "memory");
    *reg = x3;
    return x0;
}
#else
static long hc_reg(long magic, long op, long a, long b, long c, long *reg)
{
    hc_magic = magic;
    *reg = 0;
    return hc(op, a, b, c);
}
#endif

#if defined(__x86_64__) || defined(__aarch64__)
#if defined(__x86_64__)
#define NR_sched_setaffinity 203
#else
#define NR_sched_setaffinity 122
#endif
static char stack[16384] __attribute__((aligned(16)));
static volatile int ctid, here;
static volatile long bad[2], made[2];

static void calls(int t)
{
    unsigned long mask = 1ul << t;
    long magic = req[0], op = req[1], n = req[5], reg;

    hc_setup();
    sc(NR_sched_setaffinity, 0, sizeof mask, (long)&mask, 0, 0, 0);
    __atomic_add_fetch(&here, 1, __ATOMIC_SEQ_CST);
    while (here < 2)
        ;
    for (long i = 0; i < n; i++) {
        made[t]++;
        if (hc_reg(magic, op, t, i, 0, &reg) != t * n + i + 1)
            bad[t]++;
    }
}

static void second(void)
{
    calls(1);
}

static long smp(long *reg)
{
    ctid = 1;
    /* VM, FS, FILES, SIGHAND, THREAD, SYSVSEM, CHILD_CLEARTID */
    if (clone_fn(0x250f00, stack + sizeof stack, &ctid, second) < 0)
        return -1;
    calls(0);
    while (ctid)
        ;
    *reg = made[0] + made[1];
    return bad[0] + bad[1];
}
#else
static long smp(long *reg)
{
    (void)reg;
    return -1;
}
#endif

void _start_c(void *sp)
{
    long ret = 0, reg = 0;

    (void)sp;
    hc_setup();
    for (;;) {
        req[7] = 0;     /* mapped, and in a software-filled TLB */
        hc_magic = MAGIC_NEXT;
        long cmd = hc(OP_NEXT, (long)req, ret, reg);
        ret = reg = 0;
        if (cmd == CALL) {
            (void)mem;  /* as req: the host may use it */
            ret = hc_reg(req[0], req[1], req[2], req[3], req[4], &reg);
        } else if (cmd == LOOP) {
            hc_magic = req[0];
            for (long i = 0, n = req[5], op = req[1], want = req[4]; i < n; i++)
                if (hc(op, i, 0, 0) != want)
                    ret++;
        } else if (cmd == SMP) {
            ret = smp(&reg);
        } else if (cmd == MEM) {
            ret = (long)&mem;
            reg = mem;
        }
    }
}
