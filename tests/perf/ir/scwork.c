/*
 * scwork: syscall-path workloads for the Ir perf gate (tests/perf/ir/ir_gate.py). Static, built with zig cc
 * for each guest arch (and as a 32-bit x86 binary for the int 0x80 path).
 *
 *   scwork MODE N [PAUSE_MS]
 *
 * MODE (one guest unit = one loop iteration):
 *   getppid   syscall(getppid)                                   1 syscall
 *   pipe      write 1 byte to a pipe, read it back (same task)   2 syscalls
 *   zero      read 1 byte from /dev/zero, write 1 to /dev/null   2 syscalls
 *   int80     getppid through int $0x80 (32-bit x86 build only)  1 syscall
 *   all       getppid, pipe, zero (and int80 in the 32-bit build) in turn
 *
 * Each mode warms up for N/10 iterations and one pause, then runs two windows: <mode>-0 with no
 * iterations, then <mode> with N. A window prints "IW-ON <name> <n>", sleeps PAUSE_MS (default 0),
 * runs its iterations, prints "IW-OFF <name> <n>" and sleeps PAUSE_MS again; then the result
 * line "BENCH scw <mode> n=<n> ns=<ns per iteration>". The empty window measures what a window
 * costs besides the calls (the pause, the console lines), for the host side to subtract. The 32-bit build
 * names its modes c32-<mode>. The pauses let a
 * host-side callgrind toggle land outside the timed loop (ir_gate.py); times are CLOCK_MONOTONIC,
 * which under TCG without icount follows host time.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/syscall.h>

static double now_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec * 1e9 + ts.tv_nsec;
}

static void pause_ms(long ms)
{
    if (ms > 0) {
        struct timespec ts = { ms / 1000, (ms % 1000) * 1000000L };
        nanosleep(&ts, NULL);
    }
}

static int pfd[2], zfd, nfd;
static char cb;

static void it_getppid(void) { syscall(SYS_getppid); }
static void it_pipe(void) { write(pfd[1], &cb, 1); read(pfd[0], &cb, 1); }
static void it_zero(void) { read(zfd, &cb, 1); write(nfd, &cb, 1); }
#if defined(__i386__)
static void it_int80(void)
{
    long r;
    __asm__ volatile("int $0x80" : "=a"(r) : "0"(64L /* i386 getppid */) : "memory");
}
#endif

#if defined(__i386__)
#define PFX "c32-"      /* the 32-bit build's names: c32-getppid, ... */
#else
#define PFX ""
#endif

static double window(const char *name, const char *sfx, void (*f)(void), long n, long pms)
{
    printf("IW-ON " PFX "%s%s %ld\n", name, sfx, n);
    pause_ms(pms);
    double t0 = now_ns();
    for (long i = 0; i < n; i++) f();
    double t1 = now_ns();
    printf("IW-OFF " PFX "%s%s %ld\n", name, sfx, n);
    pause_ms(pms);
    return t1 - t0;
}

static void run(const char *name, void (*f)(void), long n, long pms)
{
    for (long i = 0; i < n / 10; i++) f();
    pause_ms(pms);      /* the sleep path translated before the window, not in it */
    window(name, "-0", f, 0, pms);
    double ns = window(name, "", f, n, pms);
    printf("BENCH scw " PFX "%s n=%ld ns=%.1f\n", name, n, n ? ns / n : 0);
}

int main(int argc, char **argv)
{
    setvbuf(stdout, NULL, _IOLBF, 0);
    if (argc < 3) {
        fprintf(stderr, "usage: scwork getppid|pipe|zero|int80|all N [PAUSE_MS]\n");
        return 2;
    }
    const char *m = argv[1];
    long n = atol(argv[2]), pms = argc > 3 ? atol(argv[3]) : 0;
    int all = !strcmp(m, "all");
    if (pipe(pfd) || (zfd = open("/dev/zero", O_RDONLY)) < 0 ||
        (nfd = open("/dev/null", O_WRONLY)) < 0) {
        perror("setup");
        return 1;
    }
    int done = 0;
    if (all || !strcmp(m, "getppid")) { run("getppid", it_getppid, n, pms); done++; }
    if (all || !strcmp(m, "pipe")) { run("pipe", it_pipe, n, pms); done++; }
    if (all || !strcmp(m, "zero")) { run("zero", it_zero, n, pms); done++; }
#if defined(__i386__)
    if (all || !strcmp(m, "int80")) { run("int80", it_int80, n, pms); done++; }
#endif
    if (!done) {
        fprintf(stderr, "unknown mode %s\n", m);
        return 2;
    }
    return 0;
}
