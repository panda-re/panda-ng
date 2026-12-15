/* tests/syscall_truth.py's guest program for the return paths: calls whose return is not the plain
 * return to the next instruction of the same task. Each case is announced by a marker call
 * write(-1, 0, case) (-EBADF), in order:
 *   1 iret:      (x86_64 only; elsewhere the marker alone) getpid with TF set (the kernel returns
 *                through iret); the SIGTRAP after it clears TF (SA_SIGINFO handler, rt_sigreturn)
 *   2 restart:   read on an empty pipe, interrupted by SIGALRM with SA_RESTART: the handler writes
 *                a byte to the pipe, the kernel restarts the read, which returns 1
 *   3 eintr:     the same without SA_RESTART: the read returns -EINTR
 *   4 restart_syscall: nanosleep(300 ms); a forked child stops and continues the program 50 ms
 *                in: no handler runs, so the kernel continues the sleep with restart_syscall,
 *                which returns 0; wait4 for the child
 *   5 fork:      fork; the child exits (exit_group 5); wait4 returns its pid
 *   6 vfork:     vfork (aarch64: clone(CLONE_VM | CLONE_VFORK)); the child returns from the same
 *                call at the same pc on the parent's stack, in its address space, and exits
 *                (exit_group 6) without touching memory
 *   7 thread:    clone(CLONE_VM | CLONE_THREAD | ...) on a stack of its own; the thread exits
 *                (exit 7); the parent waits on CLONE_CHILD_CLEARTID's futex
 *   8 clone3:    clone3 as fork; the child exits (exit_group 8); wait4
 *   9 clone3 vfork: clone3(CLONE_VM | CLONE_VFORK) with no stack: as 6, the child returns from
 *                the parent's call on the parent's stack (exit_group 9)
 *  10 same-site read: a thread (CLONE_VM, own stack) and the main thread block in read at one
 *                instruction (site_read), the thread on pipe A, the main thread on pipe B; a
 *                forked writer writes 2 bytes to B, then 1 byte to A: the main thread's read
 *                returns 2, then the thread's returns 1
 *  11 handler past rt_sigreturn: a SIGUSR1 handler whose first instruction is the one after its
 *                restorer's rt_sigreturn (restorer_open), so that each handler entry is a return
 *                to user mode at an rt_sigreturn's pc, on the same task and stack: SIGALRM with
 *                the same handler while the program spins (the rt_sigreturn returns to the
 *                loop), then kill(getpid(), SIGUSR1) twice (it returns past the kill); each kill
 *                returns 0 once, and no rt_sigreturn returns
 *                (8 and 9: the marker alone where clone3 is -ENOSYS, before Linux 5.3)
 *  12 execve -ENOENT: execve("/nonexistent-panda-scpaths")
 *  13 execve:    execve("/bin/true"): no return
 * Exit status (only if execve("/bin/true") fails): 100 + case.
 * Built by tests/programs/build.sh: freestanding, static, no libc (tests/programs/sys.h). */
#include "sys.h"

static void marker(long c) { sc(NR_write, -1, 0, c, 0, 0, 0); }

static __attribute__((noreturn)) void die(long c)
{
    for (;;) {
        sc(NR_exit_group, 100 + c, 0, 0, 0, 0, 0);
    }
}

static int pipefd[2];

#if defined(__x86_64__)
static void on_trap(int sig, void *info, void *uc)
{
    ((u64 *)uc)[(40 + 17 * 8) / 8] &= ~0x100ul;     /* uc_mcontext.gregs[REG_EFL]: TF off */
}

static long getpid_tf(void)
{
    long r;
    __asm__ volatile("pushfq; orq $0x100, (%%rsp); popfq; syscall"
                     : "=a"(r) : "a"(NR_getpid) : "rcx", "r11", "memory");
    return r;
}

/* vfork; the child exit_group(6)s on the spot */
static long vfork_exit(void)
{
    long r;
    __asm__ volatile("syscall; test %%rax, %%rax; jnz 1f; mov $231, %%eax; mov $6, %%edi; syscall; 1:"
                     : "=a"(r) : "a"(NR_vfork) : "rcx", "r11", "rdi", "memory");
    return r;
}

/* clone3(args, size); the child exit_group(9)s on the spot */
static long clone3_exit(void *args, long size)
{
    long r;
    __asm__ volatile("syscall; test %%rax, %%rax; jnz 1f; mov $231, %%eax; mov $9, %%edi; syscall; 1:"
                     : "=a"(r) : "a"(NR_clone3), "D"(args), "S"(size) : "rcx", "r11", "memory");
    return r;
}
#elif defined(__aarch64__)
static long vfork_exit(void)
{
    register long x0 __asm__("x0") = CLONE_VM | CLONE_VFORK | SIGCHLD;
    __asm__ volatile("mov x8, #220; mov x1, #0; mov x2, #0; mov x3, #0; mov x4, #0; svc #0;"
                     "cbnz x0, 1f; mov x0, #6; mov x8, #94; svc #0; 1:"
                     : "+r"(x0) : : "x1", "x2", "x3", "x4", "x8", "memory");
    return x0;
}

static long clone3_exit(void *args, long size)
{
    register long x0 __asm__("x0") = (long)args;
    register long x1 __asm__("x1") = size;
    __asm__ volatile("mov x8, #435; svc #0; cbnz x0, 1f; mov x0, #9; mov x8, #94; svc #0; 1:"
                     : "+r"(x0) : "r"(x1) : "x8", "memory");
    return x0;
}
#elif defined(__arm__)
static long vfork_exit(void)
{
    register long r0 __asm__("r0");
    __asm__ volatile("mov r7, #190; svc #0; cmp r0, #0; bne 1f; mov r0, #6; mov r7, #248; svc #0; 1:"
                     : "=r"(r0) : : "r7", "memory");
    return r0;
}

static long clone3_exit(void *args, long size)
{
    register long r0 __asm__("r0") = (long)args;
    register long r1 __asm__("r1") = size;
    __asm__ volatile("movw r7, #435; svc #0; cmp r0, #0; bne 1f; mov r0, #9; mov r7, #248; svc #0; 1:"
                     : "+r"(r0) : "r"(r1) : "r7", "memory");
    return r0;
}
#elif defined(__i386__)
static long vfork_exit(void)
{
    long r;
    __asm__ volatile("int $0x80; test %%eax, %%eax; jnz 1f; mov $252, %%eax; mov $6, %%ebx; int $0x80; 1:"
                     : "=a"(r) : "a"(NR_vfork) : "ebx", "memory");
    return r;
}

static long clone3_exit(void *args, long size)
{
    long r;
    __asm__ volatile("int $0x80; test %%eax, %%eax; jnz 1f; mov $252, %%eax; mov $9, %%ebx; int $0x80; 1:"
                     : "=a"(r) : "a"(NR_clone3), "b"(args), "c"(size) : "memory");
    return r;
}
#elif defined(__riscv)
static long vfork_exit(void)
{
    register long a0 __asm__("a0") = CLONE_VM | CLONE_VFORK | SIGCHLD;
    __asm__ volatile("li a7, 220\n li a1, 0\n li a2, 0\n li a3, 0\n li a4, 0\n ecall\n"
                     " bnez a0, 1f\n li a0, 6\n li a7, 94\n ecall\n1:"
                     : "+r"(a0) : : "a1", "a2", "a3", "a4", "a7", "memory");
    return a0;
}

static long clone3_exit(void *args, long size)
{
    register long a0 __asm__("a0") = (long)args;
    register long a1 __asm__("a1") = size;
    __asm__ volatile("li a7, 435\n ecall\n bnez a0, 1f\n li a0, 9\n li a7, 94\n ecall\n1:"
                     : "+r"(a0) : "r"(a1) : "a7", "memory");
    return a0;
}
#elif defined(__loongarch64)
#define LA_CLOBBER "$a7", "$t0", "$t1", "$t2", "$t3", "$t4", "$t5", "$t6", "$t7", "$t8", "memory"
static long vfork_exit(void)
{
    register long a0 __asm__("$a0") = CLONE_VM | CLONE_VFORK | SIGCHLD;
    __asm__ volatile("li.w $a7, 220\n move $a1, $zero\n move $a2, $zero\n move $a3, $zero\n"
                     " move $a4, $zero\n syscall 0\n bnez $a0, 1f\n li.w $a0, 6\n li.w $a7, 94\n"
                     " syscall 0\n1:"
                     : "+r"(a0) : : "$a1", "$a2", "$a3", "$a4", LA_CLOBBER);
    return a0;
}

static long clone3_exit(void *args, long size)
{
    register long a0 __asm__("$a0") = (long)args;
    register long a1 __asm__("$a1") = size;
    __asm__ volatile("li.w $a7, 435\n syscall 0\n bnez $a0, 1f\n li.w $a0, 9\n li.w $a7, 94\n"
                     " syscall 0\n1:"
                     : "+r"(a0) : "r"(a1) : LA_CLOBBER);
    return a0;
}
#elif defined(__mips__)
/* clone(CLONE_VM | CLONE_VFORK | SIGCHLD) (MIPS has no vfork); the child exit_group(6)s */
static long vfork_exit(void)
{
    register long v0 __asm__("$2"), a3 __asm__("$7");
    register long a0 __asm__("$4") = CLONE_VM | CLONE_VFORK | SIGCHLD;
    __asm__ volatile(".set push\n.set noreorder\n"
#if _MIPS_SIM == _ABIO32
                     " addiu $sp, $sp, -32\n sw $0, 16($sp)\n move $5, $0\n move $6, $0\n"
                     " move $7, $0\n li $2, 4120\n syscall\n bnez $7, 1f\n nop\n bnez $2, 1f\n"
                     " nop\n li $4, 6\n li $2, 4246\n syscall\n1: addiu $sp, $sp, 32\n"
#else
                     " move $5, $0\n move $6, $0\n move $7, $0\n move $8, $0\n li $2, 5055\n"
                     " syscall\n bnez $7, 1f\n nop\n bnez $2, 1f\n nop\n li $4, 6\n li $2, 5205\n"
                     " syscall\n1:\n"
#endif
                     ".set pop"
                     : "=r"(v0), "=r"(a3), "+r"(a0) : : "$1", "$3", "$5", "$6", "$8", "$9", "$10",
                       "$11", "$12", "$13", "$14", "$15", "$24", "$25", "hi", "lo", "memory");
    return a3 ? -v0 : v0;
}

static long clone3_exit(void *args, long size)
{
    register long v0 __asm__("$2"), a3 __asm__("$7");
    register long a0 __asm__("$4") = (long)args, a1 __asm__("$5") = size;
    __asm__ volatile(".set push\n.set noreorder\n"
#if _MIPS_SIM == _ABIO32
                     " li $2, 4435\n syscall\n bnez $7, 1f\n nop\n bnez $2, 1f\n nop\n li $4, 9\n"
                     " li $2, 4246\n syscall\n1:\n"
#else
                     " li $2, 5435\n syscall\n bnez $7, 1f\n nop\n bnez $2, 1f\n nop\n li $4, 9\n"
                     " li $2, 5205\n syscall\n1:\n"
#endif
                     ".set pop"
                     : "=r"(v0), "=r"(a3), "+r"(a0) : "r"(a1) : "$1", "$3", "$6", "$8", "$9",
                       "$10", "$11", "$12", "$13", "$14", "$15", "$24", "$25", "hi", "lo",
                       "memory");
    return a3 ? -v0 : v0;
}
#elif defined(__powerpc__)
static long vfork_exit(void)
{
    register long r3 __asm__("r3");
    __asm__ volatile("li 0, 189\n sc\n bns+ 2f\n neg 3, 3\n b 1f\n"
                     "2: cmpwi 3, 0\n bne 1f\n li 3, 6\n li 0, 234\n sc\n1:"
                     : "=r"(r3) : : "r0", "r4", "r5", "r6", "r7", "r8", "r9", "r10", "r11",
                       "r12", "cr0", "ctr", "memory");
    return r3;
}

static long clone3_exit(void *args, long size)
{
    register long r3 __asm__("r3") = (long)args;
    register long r4 __asm__("r4") = size;
    __asm__ volatile("li 0, 435\n sc\n bns+ 2f\n neg 3, 3\n b 1f\n"
                     "2: cmpwi 3, 0\n bne 1f\n li 3, 9\n li 0, 234\n sc\n1:"
                     : "+r"(r3), "+r"(r4) : : "r0", "r5", "r6", "r7", "r8", "r9", "r10", "r11",
                       "r12", "cr0", "ctr", "memory");
    return r3;
}
#endif

/* case 11: rt_sigreturn, and at once the handler, which sets usr1_seen */
volatile int usr1_seen;
void restorer_open(void);
void on_usr1_past(int sig, void *info, void *uc);
#if defined(__x86_64__)
__asm__(".text\n.globl restorer_open\nrestorer_open:\n mov $15, %eax\n syscall\n"
        ".globl on_usr1_past\non_usr1_past:\n movl $1, usr1_seen(%rip)\n ret\n");
#elif defined(__aarch64__)
__asm__(".text\n.globl restorer_open\nrestorer_open:\n mov x8, #139\n svc #0\n"
        ".globl on_usr1_past\non_usr1_past:\n adrp x9, usr1_seen\n mov w10, #1\n"
        " str w10, [x9, #:lo12:usr1_seen]\n ret\n");
#elif defined(__arm__)
__asm__(".text\n.arm\n.globl restorer_open\nrestorer_open:\n mov r7, #173\n svc #0\n"
        ".globl on_usr1_past\non_usr1_past:\n ldr r12, 1f\n mov r3, #1\n str r3, [r12]\n bx lr\n"
        "1: .word usr1_seen\n");
#elif defined(__i386__)
__asm__(".text\n.globl restorer_open\nrestorer_open:\n mov $173, %eax\n int $0x80\n"
        ".globl on_usr1_past\non_usr1_past:\n movl $1, usr1_seen\n ret\n");
#elif defined(__riscv)
/* (riscv, loongarch, MIPS and PowerPC return from handlers through the vDSO: the handler alone) */
__asm__(".text\n.globl restorer_open\nrestorer_open:\n li a7, 139\n ecall\n"
        ".globl on_usr1_past\non_usr1_past:\n lla t0, usr1_seen\n li t1, 1\n sw t1, 0(t0)\n ret\n");
#elif defined(__loongarch64)
/* (as riscv: the handler returns through the vDSO) */
__asm__(".text\n.globl restorer_open\nrestorer_open:\n li.w $a7, 139\n syscall 0\n"
        ".globl on_usr1_past\non_usr1_past:\n la.pcrel $t0, usr1_seen\n li.w $t1, 1\n"
        " st.w $t1, $t0, 0\n jirl $zero, $ra, 0\n");
#elif defined(__mips__) && _MIPS_SIM == _ABIO32
__asm__(".text\n.set push\n.set noreorder\n.globl restorer_open\nrestorer_open:\n"
        " li $2, 4193\n syscall\n.globl on_usr1_past\non_usr1_past:\n"
        " lui $8, %hi(usr1_seen)\n li $9, 1\n jr $31\n sw $9, %lo(usr1_seen)($8)\n.set pop\n");
#elif defined(__mips__)
__asm__(".text\n.set push\n.set noreorder\n.globl restorer_open\nrestorer_open:\n"
        " li $2, 5211\n syscall\n.globl on_usr1_past\non_usr1_past:\n"
        " dla $8, usr1_seen\n li $9, 1\n jr $31\n sw $9, 0($8)\n.set pop\n");
#elif defined(__powerpc64__)
__asm__(".text\n.globl restorer_open\nrestorer_open:\n li 0, 172\n sc\n"
        ".globl on_usr1_past\non_usr1_past:\n lis 9, usr1_seen@highest\n ori 9, 9, usr1_seen@higher\n"
        " rldicr 9, 9, 32, 31\n oris 9, 9, usr1_seen@h\n ori 9, 9, usr1_seen@l\n li 10, 1\n"
        " stw 10, 0(9)\n blr\n");
#elif defined(__powerpc__)
__asm__(".text\n.globl restorer_open\nrestorer_open:\n li 0, 172\n sc\n"
        ".globl on_usr1_past\non_usr1_past:\n lis 9, usr1_seen@ha\n li 10, 1\n"
        " stw 10, usr1_seen@l(9)\n blr\n");
#endif

static void handle_past(int sig)
{
    struct ksigaction a = KSIGACTION(on_usr1_past, SA_SIGINFO, restorer_open);
    sc(NR_rt_sigaction, sig, (long)&a, 0, KSIGSET, 0, 0);
}

static void on_alarm_write(int sig) { sc(NR_write, pipefd[1], (long)"x", 1, 0, 0, 0); }

static void on_alarm(int sig) {}

/* The one read instruction both of case 10's threads block in. */
__attribute__((noinline)) static long site_read(long fd, char *buf, long n)
{
    return sc(NR_read, fd, (long)buf, n, 0, 0, 0);
}

static volatile int tid_word;
static char thread_stack[16384] __attribute__((aligned(16)));
static int pipe_a[2], pipe_b[2];
static volatile long thread_ret;
static char thread_buf[8];

static void thread_exit7(void)
{
    sc(NR_exit, 7, 0, 0, 0, 0, 0);
}

static void thread_read(void)
{
    thread_ret = site_read(pipe_a[0], thread_buf, sizeof(thread_buf));
}

static void wait_thread(void)
{
    while (tid_word) {
        sc(NR_futex, (long)&tid_word, FUTEX_WAIT, tid_word, 0, 0, 0);
    }
}

void _start_c(void *sp)
{
    char buf[8];
    long r;

    marker(1);                                      /* iret */
#if defined(__x86_64__)
    handle(SIGTRAP, on_trap, SA_SIGINFO);
    if (getpid_tf() <= 0) die(1);
#endif

    marker(2);                                      /* restart */
    if (sc(NR_pipe2, (long)pipefd, 0, 0, 0, 0, 0)) die(2);
    handle(SIGALRM, on_alarm_write, SA_RESTART);
    alarm_in(50000, 0);
    if (sc(NR_read, pipefd[0], (long)buf, 1, 0, 0, 0) != 1) die(2);

    marker(3);                                      /* eintr */
    handle(SIGALRM, on_alarm, 0);
    alarm_in(50000, 0);
    if (sc(NR_read, pipefd[0], (long)buf, 1, 0, 0, 0) != -EINTR) die(3);

    marker(4);                                      /* restart_syscall */
    {
        long ts[2] = { 0, 300000000 }, child_ts[2] = { 0, 50000000 };
        long parent = sc(NR_getpid, 0, 0, 0, 0, 0, 0);
        long child = sys_fork();
        if (child == 0) {
            sc(NR_nanosleep, (long)child_ts, 0, 0, 0, 0, 0);
            sc(NR_kill, parent, SIGSTOP, 0, 0, 0, 0);
            sc(NR_kill, parent, SIGCONT, 0, 0, 0, 0);
            for (;;) sc(NR_exit_group, 4, 0, 0, 0, 0, 0);
        }
        if (child < 0 || sc(NR_nanosleep, (long)ts, 0, 0, 0, 0, 0) != 0) die(4);
        if (sc(NR_wait4, child, 0, 0, 0, 0, 0) != child) die(4);
    }

    marker(5);                                      /* fork */
    r = sys_fork();
    if (r == 0) {
        for (;;) sc(NR_exit_group, 5, 0, 0, 0, 0, 0);
    }
    if (r < 0 || sc(NR_wait4, r, 0, 0, 0, 0, 0) != r) die(5);

    marker(6);                                      /* vfork: the child must not return here */
    r = vfork_exit();
    if (r < 0 || sc(NR_wait4, r, 0, 0, 0, 0, 0) != r) die(6);

    marker(7);                                      /* thread */
    tid_word = 1;
    r = clone_fn(CLONE_THREAD_FLAGS, thread_stack + sizeof(thread_stack), &tid_word, thread_exit7);
    if (r < 0) die(7);
    wait_thread();

    marker(8);                                      /* clone3 as fork */
    int clone3 = 1;
    {
        u64 ca[11] = { 0, 0, 0, 0, SIGCHLD };       /* flags, pidfd, child_tid, parent_tid, exit_signal */
        r = sc(NR_clone3, (long)ca, sizeof(ca), 0, 0, 0, 0);
        if (r == 0) {
            for (;;) sc(NR_exit_group, 8, 0, 0, 0, 0, 0);
        }
        if (r == -ENOSYS) clone3 = 0;               /* before Linux 5.3 */
        else if (r < 0 || sc(NR_wait4, r, 0, 0, 0, 0, 0) != r) die(8);
    }

    marker(9);                                      /* clone3 vfork, on the parent's stack */
    if (clone3) {
        static u64 ca[11] = { CLONE_VM | CLONE_VFORK, 0, 0, 0, SIGCHLD };
        r = clone3_exit(ca, sizeof(ca));
        if (r < 0 || sc(NR_wait4, r, 0, 0, 0, 0, 0) != r) die(9);
    }

    marker(10);                                     /* same-site read in two threads */
    {
        long ts[2] = { 0, 100000000 }, writer;
        if (sc(NR_pipe2, (long)pipe_a, 0, 0, 0, 0, 0) || sc(NR_pipe2, (long)pipe_b, 0, 0, 0, 0, 0))
            die(10);
        tid_word = 1;
        thread_ret = 0;
        if (clone_fn(CLONE_THREAD_FLAGS, thread_stack + sizeof(thread_stack), &tid_word,
                     thread_read) < 0) die(10);
        writer = sys_fork();
        if (writer == 0) {
            sc(NR_nanosleep, (long)ts, 0, 0, 0, 0, 0);
            sc(NR_write, pipe_b[1], (long)"xx", 2, 0, 0, 0);
            sc(NR_nanosleep, (long)ts, 0, 0, 0, 0, 0);
            sc(NR_write, pipe_a[1], (long)"y", 1, 0, 0, 0);
            for (;;) sc(NR_exit_group, 10, 0, 0, 0, 0, 0);
        }
        if (writer < 0 || site_read(pipe_b[0], buf, sizeof(buf)) != 2) die(10);
        wait_thread();
        if (thread_ret != 1 || sc(NR_wait4, writer, 0, 0, 0, 0, 0) != writer) die(10);
    }

    marker(11);                                     /* a handler just past rt_sigreturn */
    {
        long pid = sc(NR_getpid, 0, 0, 0, 0, 0, 0);
        handle_past(SIGALRM);
        handle_past(SIGUSR1);
        alarm_in(20000, 0);
        while (!usr1_seen) {
        }
        for (int i = 0; i < 2; i++) {
            usr1_seen = 0;
            if (sc(NR_kill, pid, SIGUSR1, 0, 0, 0, 0) != 0 || !usr1_seen) die(11);
        }
    }

    marker(12);                                     /* execve -ENOENT */
    {
        char *argv[] = { "true", 0 };
        if (sc(NR_execve, (long)"/nonexistent-panda-scpaths", (long)argv, 0, 0, 0, 0) != -2) die(12);
        marker(13);                                 /* execve */
        sc(NR_execve, (long)"/bin/true", (long)argv, 0, 0, 0, 0);
    }
    die(13);
}
