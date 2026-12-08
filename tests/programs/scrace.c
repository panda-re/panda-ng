/* tests/syscall_races.py's guest program: calls whose return never comes, or comes somewhere
 * unusual, in the ways that can leave a pending call behind. Argument 1 is the mode:
 *   kill:   200 rounds of: fork a child that blocks in read on a pipe nobody writes, sleep 10 ms,
 *           SIGKILL it, wait4 for it. Then 4 children of the same program (the killed tasks'
 *           kernel stacks reused) each take a 1 ms SIGALRM interval timer whose SA_RESTART handler
 *           writes a byte to the child's pipe, and read 250 bytes one at a time (each read blocks
 *           until the handler runs, then restarts and returns 1).
 *   jmp:    a 1 ms SIGALRM interval timer whose handler (SA_NODEFER) never returns: it jumps
 *           (__builtin_longjmp, as siglongjmp) back to the loop, which reads an empty pipe and
 *           calls getpid, both through one system call instruction (call_shared), until 10000
 *           handlers have run.
 *   exec:   a 1 ms SIGALRM interval timer with an empty SA_RESTART handler; 3000 rounds of execve
 *           of three missing paths (a shell walking PATH); each fails with -ENOENT.
 *   vfkill: 40 rounds of: fork a child that clones with CLONE_VM | CLONE_VFORK (the clone child
 *           sleeps 200 ms on a stack of its own, then exits), sleep 20 ms, SIGKILL the child
 *           blocked in its clone, wait4 for it. Then wait 250 ms for the clone children to exit.
 * Exit status 0, or 10 + the step that went wrong.
 * Built by tests/programs/build.sh: freestanding, static, no libc (tests/programs/sys.h). */
#include "sys.h"

#define SIGKILL 9
#define SA_NODEFER 0x40000000
#define ENOENT 2

static __attribute__((noreturn)) void die(long c)
{
    for (;;) {
        sc(NR_exit_group, c, 0, 0, 0, 0, 0);
    }
}

/* inlined: constant divisions only (no libgcc division helpers on arm) */
static inline __attribute__((always_inline)) void sleep_us(long us)
{
    long ts[2] = { us / 1000000, (us % 1000000) * 1000 };
    sc(NR_nanosleep, (long)ts, 0, 0, 0, 0, 0);
}

/* wait4 for @pid; its exit status, or 128 + its signal */
static long reap(long pid)
{
    int st = 0;
    if (sc(NR_wait4, pid, (long)&st, 0, 0, 0, 0) != pid) {
        return -1;
    }
    return (st & 0x7f) ? 128 + (st & 0x7f) : (st >> 8) & 0xff;
}

static int pipefd[2];

static void on_alarm(int sig) {}

static void on_alarm_write(int sig) { sc(NR_write, pipefd[1], (long)"x", 1, 0, 0, 0); }

static void kill_reuse(void)
{
    char c;
    long pids[4];

    if (sc(NR_pipe2, (long)pipefd, 0, 0, 0, 0, 0)) {
        die(10);
    }
    for (int i = 0; i < 200; i++) {
        long pid = sys_fork();
        if (pid == 0) {
            sc(NR_read, pipefd[0], (long)&c, 1, 0, 0, 0);
            die(20);
        }
        if (pid < 0) {
            die(11);
        }
        sleep_us(10000);
        sc(NR_kill, pid, SIGKILL, 0, 0, 0, 0);
        if (reap(pid) != 128 + SIGKILL) {
            die(12);
        }
    }
    for (int k = 0; k < 4; k++) {
        pids[k] = sys_fork();
        if (pids[k] == 0) {
            if (sc(NR_pipe2, (long)pipefd, 0, 0, 0, 0, 0)) {
                die(13);
            }
            handle(SIGALRM, on_alarm_write, SA_RESTART);
            alarm_in(1000, 1000);
            for (int r = 0; r < 250; r++) {
                if (sc(NR_read, pipefd[0], (long)&c, 1, 0, 0, 0) != 1) {
                    die(14);
                }
            }
            alarm_in(0, 0);
            die(0);
        }
    }
    for (int k = 0; k < 4; k++) {
        if (reap(pids[k]) != 0) {
            die(15);
        }
    }
    die(0);
}

/* One system call instruction for every call of the jmp loop (not inlined) */
static __attribute__((noinline)) long call_shared(long n, long a, long b, long c)
{
    return sc(n, a, b, c, 0, 0, 0);
}

static void *jb[5];
static volatile int jumps;

static void on_alarm_jump(int sig)
{
    jumps++;
    __builtin_longjmp(jb, 1);
}

static __attribute__((noinline)) void jmp_loop(void)
{
    static char c;

    __builtin_setjmp(jb);
    while (jumps < 10000) {
        call_shared(NR_getpid, 0, 0, 0);
        call_shared(NR_read, pipefd[0], (long)&c, 1);
    }
}

static void jmp(void)
{
    if (sc(NR_pipe2, (long)pipefd, 0, 0, 0, 0, 0)) {
        die(10);
    }
    handle(SIGALRM, on_alarm_jump, SA_NODEFER);
    alarm_in(1000, 1000);
    jmp_loop();
    alarm_in(0, 0);
    die(0);
}

static void exec_enoent(void)
{
    static char *const paths[3] = { "/nonexistent-a/scrace", "/nonexistent-b/scrace",
                                    "/nonexistent-c/scrace" };
    char *argv[2] = { "scrace", 0 };
    char *envp[1] = { 0 };

    handle(SIGALRM, on_alarm, SA_RESTART);
    alarm_in(1000, 1000);
    for (int r = 0; r < 1000; r++) {
        for (int p = 0; p < 3; p++) {
            if (sc(NR_execve, (long)paths[p], (long)argv, (long)envp, 0, 0, 0) != -ENOENT) {
                die(10);
            }
        }
    }
    alarm_in(0, 0);
    die(0);
}

static char vstack[16384] __attribute__((aligned(16)));
static volatile int vtid;

static void vchild(void) { sleep_us(200000); }

static void vfork_killed(void)
{
    for (int i = 0; i < 40; i++) {
        long pid = sys_fork();
        if (pid == 0) {
            clone_fn(CLONE_VM | CLONE_VFORK | SIGCHLD, vstack + sizeof(vstack), &vtid, vchild);
            die(20);
        }
        if (pid < 0) {
            die(10);
        }
        sleep_us(20000);
        sc(NR_kill, pid, SIGKILL, 0, 0, 0, 0);
        if (reap(pid) != 128 + SIGKILL) {
            die(11);
        }
    }
    sleep_us(250000);
    die(0);
}

void _start_c(long *sp)
{
    char *mode = sp[0] > 1 ? (char *)sp[2] : "";

    if (mode[0] == 'k') {
        kill_reuse();
    } else if (mode[0] == 'j') {
        jmp();
    } else if (mode[0] == 'e') {
        exec_enoent();
    } else if (mode[0] == 'v') {
        vfork_killed();
    }
    die(2);
}
