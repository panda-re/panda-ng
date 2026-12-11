/*
 * The guest program of tests/guest_write_user.py: pages a user-mode store may and may not write.
 *
 * usage: write_user <file>
 *
 * Maps one page each (the table's order, passed to the test by the READY hypercall):
 *   0 RW    anonymous, written: present and writable
 *   1 RO    <file> mapped read-only and private, read: the file's page cache
 *   2 ZERO  anonymous and writable, only read: the shared zero page
 *   3 COW   anonymous, written, then shared with a forked child: copy-on-write
 *   4 SPAN  the last 8 bytes of a written page, then a page only read (zero page)
 *   5 HOLE  an unmapped page
 * Then hypercall READY(table, page size); the test writes each region. Afterwards it checks that
 * RW holds 0x5a bytes and that nothing else changed (the file, the zero page, both copies of COW,
 * either half of SPAN), and reports DONE(bad regions, child status) by hypercall.
 */
#define _GNU_SOURCE
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <unistd.h>

#define MAGIC 0x46525431L      /* "FRT1" */

#if defined(__x86_64__)
static long hc(long op, long a, long b)
{
    register long r10 __asm__("r10") = b;
    long ret = MAGIC;
    __asm__ volatile("out %%eax, $0x88" : "+a"(ret) : "D"(MAGIC), "S"(op), "d"(a), "r"(r10)
                     : "memory");
    return ret;
}
#include <sys/io.h>
static void hc_setup(void) { ioperm(0x88, 4, 1); }
#elif defined(__aarch64__)
static long hc(long op, long a, long b)
{
    register long x8 __asm__("x8") = MAGIC, x0 __asm__("x0") = MAGIC;
    register long x1 __asm__("x1") = op, x2 __asm__("x2") = a, x3 __asm__("x3") = b;
    __asm__ volatile(".inst 0xd500501f" : "+r"(x0) : "r"(x8), "r"(x1), "r"(x2), "r"(x3)
                     : "memory");
    return x0;
}
static void hc_setup(void) {}
#elif defined(__riscv)
static long hc(long op, long a, long b)
{
    register long a7 __asm__("a7") = MAGIC, a0 __asm__("a0") = MAGIC;
    register long a1 __asm__("a1") = op, a2 __asm__("a2") = a, a3 __asm__("a3") = b;
    __asm__ volatile(".4byte 0x00004013" : "+r"(a0) : "r"(a7), "r"(a1), "r"(a2), "r"(a3)
                     : "memory");
    return a0;
}
static void hc_setup(void) {}
#elif defined(__arm__)
/* penguin's arm hypercall: mcr p7, 0, r0, c0, c0, 0 (the number in r7) */
static long hc(long op, long a, long b)
{
    register long r7 __asm__("r7") = MAGIC, r0 __asm__("r0") = MAGIC;
    register long r1 __asm__("r1") = op, r2 __asm__("r2") = a, r3 __asm__("r3") = b;
    __asm__ volatile("mcr p7, 0, r0, c0, c0, 0" : "+r"(r0) : "r"(r7), "r"(r1), "r"(r2), "r"(r3)
                     : "memory");
    return r0;
}
static void hc_setup(void) {}
#elif defined(__mips__)
/* penguin's mips hypercall: movz $0, $0, $0 (the number in $v0) */
static long hc(long op, long a, long b)
{
    register long v0 __asm__("$2") = MAGIC, a0 __asm__("$4") = MAGIC;
    register long a1 __asm__("$5") = op, a2 __asm__("$6") = a, a3 __asm__("$7") = b;
    __asm__ volatile(".word 0x0000000a" : "+r"(v0) : "r"(a0), "r"(a1), "r"(a2), "r"(a3)
                     : "memory");
    return v0;
}
static void hc_setup(void) {}
#elif defined(__powerpc__)
/* penguin's ppc hypercall: xori 10, 10, 0 (the number in r0) */
static long hc(long op, long a, long b)
{
    register long r0 __asm__("r0") = MAGIC, r3 __asm__("r3") = MAGIC;
    register long r4 __asm__("r4") = op, r5 __asm__("r5") = a, r6 __asm__("r6") = b;
    __asm__ volatile(".long 0x694a0000" : "+r"(r3) : "r"(r0), "r"(r4), "r"(r5), "r"(r6)
                     : "memory");
    return r3;
}
static void hc_setup(void) {}
#endif

static int all(const volatile unsigned char *p, int c, long n)
{
    for (long i = 0; i < n; i++)
        if (p[i] != c)
            return 0;
    return 1;
}

int main(int argc, char **argv)
{
    long pg = sysconf(_SC_PAGESIZE);
    int prot = PROT_READ | PROT_WRITE, fl = MAP_PRIVATE | MAP_ANONYMOUS, fd, pfd[2], bad = 0, st = -1;
    volatile unsigned char *rw, *ro, *zero, *cow, *span, *hole;
    uint64_t table[6];
    unsigned char fb[64];
    volatile unsigned sink = 0;
    pid_t child;

    if (argc < 2)
        return 2;
    hc_setup();
    fd = open(argv[1], O_RDWR | O_CREAT | O_TRUNC, 0644);
    memset(fb, 'F', sizeof fb);
    for (long i = 0; i < pg; i += sizeof fb)
        write(fd, fb, sizeof fb);
    rw = mmap(0, pg, prot, fl, -1, 0);
    ro = mmap(0, pg, PROT_READ, MAP_PRIVATE, fd, 0);
    zero = mmap(0, pg, prot, fl, -1, 0);
    cow = mmap(0, pg, prot, fl, -1, 0);
    span = mmap(0, 2 * pg, prot, fl, -1, 0);
    hole = mmap(0, pg, prot, fl, -1, 0);
    munmap((void *)hole, pg);
    memset((void *)cow, 0x22, pg);
    sink += ro[0] + zero[0] + span[pg];
    pipe(pfd);
    child = fork();
    if (child == 0) {
        char c;
        read(pfd[0], &c, 1);
        _exit(all(cow, 0x22, pg) ? 0 : 1);
    }
    /* after the fork: these are the parent's own pages, not shared with the child */
    memset((void *)rw, 0x11, pg);
    memset((void *)span, 0x33, pg);
    table[0] = (uintptr_t)rw;
    table[1] = (uintptr_t)ro;
    table[2] = (uintptr_t)zero;
    table[3] = (uintptr_t)cow;
    table[4] = (uintptr_t)span + pg - 8;
    table[5] = (uintptr_t)hole;
    hc(1, (long)(uintptr_t)table, pg);
    bad |= !all(rw, 0x5a, pg) << 0;
    bad |= !all(ro, 'F', pg) << 1;
    pread(fd, fb, sizeof fb, 0);
    bad |= !all(fb, 'F', sizeof fb) << 1;
    bad |= !all(zero, 0, pg) << 2;
    bad |= !all(cow, 0x22, pg) << 3;
    bad |= !(all(span, 0x33, pg) && all(span + pg, 0, pg)) << 4;
    write(pfd[1], "x", 1);
    waitpid(child, &st, 0);
    printf("write_user bad=%#x child=%#x\n", bad, st);
    hc(2, bad, st);
    return 0;
}
