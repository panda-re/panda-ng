/*
 * The guest program of tests/inject_pagein.py: pages that are not present when a session reads
 * or writes them, for ctx.read/ctx.write's page-in.
 *
 * usage: pagein <file> <phases>
 *
 * Pages are the kernel's (sysconf(_SC_PAGESIZE), at most 64 KiB; "pagesize" below). <file> holds
 * 3 pages of 64 KiB of pattern (byte i: (i * 13 + i / 4096) & 0xff). For each phase p it maps, all
 * untouched unless said:
 *   fresh  2 anonymous pages: the test reads page 0 (zero), writes DATA at page 1 + 0x10
 *   span   2 anonymous pages: the test writes DATA at the end of page 0 - 4 (across the boundary)
 *   filer  <file> page 0, private and read-only: the test reads it
 *   filew  <file> page 1, private and writable: the test writes DATA at 0x20 (not the file)
 *   ro     <file> page 2, private and read-only: the test's writes must fail, its read not
 *   cow    1 anonymous page, written (0xc0 + p) before a fork: the test writes DATA at 0x30 in
 *          this process; the child's copy must keep 0xc0 + p
 *   hole   the middle page of 3, unmapped (mapped after all the others, so that none fills it)
 * DATA for region r (the index in the list above) and phase p: 50 47 r p a5 5a r^p 77.
 * After the fork the parent puts "PAGEINPA" and its pid in marker (for a test without system-call
 * entries to find it by). It prints "pagesize <bytes>", "marker <hex>", "addr <p> <name> <hex>"
 * lines and "ready", then sleeps in 123456789 ns naps (the
 * child in 987654321 ns naps) until /tmp/pagein.go exists. Then each checks its memory and the
 * file and prints "check <p> <name> ok|bad" and, last, "done <bad>" (the parent, after the
 * child's "child <bad>").
 */
#define _GNU_SOURCE
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define MAXPG 65536
#define MAXP 4
enum { FRESH, SPAN, FILER, FILEW, RO, COW, HOLE, NREG };
static const char *names[NREG] = {"fresh", "span", "filer", "filew", "ro", "cow", "hole"};
static unsigned char *reg[MAXP][NREG];
static long PG;
static volatile unsigned long long marker[2];

static void data(unsigned char *d, int r, int p)
{
    unsigned char v[8] = {0x50, 0x47, r, p, 0xa5, 0x5a, r ^ p, 0x77};
    memcpy(d, v, 8);
}

static unsigned char pat(long i)
{
    return (i * 13 + i / 4096) & 0xff;
}

static int expect(const unsigned char *m, long n, long base, long at, int r, int p, int pattern)
{
    unsigned char d[8];

    data(d, r, p);
    for (long i = 0; i < n; i++) {
        unsigned char want = pattern ? pat(base + i) : 0;
        if (at >= 0 && i >= at && i < at + 8) {
            want = d[i - at];
        }
        if (m[i] != want) {
            return 0;
        }
    }
    return 1;
}

static void nap(long ns)
{
    struct timespec ts = {0, ns};
    while (access("/tmp/pagein.go", F_OK) != 0) {
        nanosleep(&ts, NULL);
    }
}

static unsigned char *map(int prot, int fd, long off)
{
    void *m = mmap(NULL, fd < 0 ? 2 * PG : PG, prot,
                   fd < 0 ? MAP_PRIVATE | MAP_ANONYMOUS : MAP_PRIVATE, fd, off);
    if (m == MAP_FAILED) {
        perror("mmap");
        exit(2);
    }
    return m;
}

int main(int argc, char **argv)
{
    int fd, np, bad = 0, st = 0;
    pid_t child;
    static unsigned char buf[3 * MAXPG];

    PG = sysconf(_SC_PAGESIZE);
    if (PG < 4096 || PG > MAXPG) {
        return 2;
    }
    if (argc < 3 || (fd = open(argv[1], O_RDONLY)) < 0) {
        return 2;
    }
    np = atoi(argv[2]);
    if (np < 1 || np > MAXP) {
        return 2;
    }
    for (int p = 0; p < np; p++) {
        reg[p][FRESH] = map(PROT_READ | PROT_WRITE, -1, 0);
        reg[p][SPAN] = map(PROT_READ | PROT_WRITE, -1, 0);
        reg[p][FILER] = map(PROT_READ, fd, 0);
        reg[p][FILEW] = map(PROT_READ | PROT_WRITE, fd, PG);
        reg[p][RO] = map(PROT_READ, fd, 2 * PG);
        reg[p][COW] = map(PROT_READ | PROT_WRITE, -1, 0);
        memset(reg[p][COW], 0xc0 + p, PG);
    }
    /* last: a later one-page mapping could fill a hole */
    for (int p = 0; p < np; p++) {
        reg[p][HOLE] = mmap(NULL, 3 * PG, PROT_READ | PROT_WRITE,
                            MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        munmap(reg[p][HOLE] + PG, PG);
        reg[p][HOLE] += PG;
    }
    child = fork();
    if (child == 0) {
        nap(987654321);
        for (int p = 0; p < np; p++) {
            int ok = 1;
            for (int i = 0; i < PG; i++) {
                ok &= reg[p][COW][i] == 0xc0 + p;
            }
            printf("check %d childcow %s\n", p, ok ? "ok" : "bad");
            bad += !ok;
        }
        printf("child %d\n", bad);
        fflush(stdout);
        return bad ? 1 : 0;
    }
    memcpy((void *)marker, "PAGEINPA", 8);
    marker[1] = getpid();
    printf("pagesize %ld\nmarker %lx\n", PG, (unsigned long)marker);
    for (int p = 0; p < np; p++) {
        for (int r = 0; r < NREG; r++) {
            printf("addr %d %s %lx\n", p, names[r], (unsigned long)reg[p][r]);
        }
    }
    printf("ready %d\n", (int)getpid());
    fflush(stdout);
    nap(123456789);
    waitpid(child, &st, 0);
    for (int p = 0; p < np; p++) {
        unsigned char d[8];
        int ok[NREG] = {0};

        ok[FRESH] = expect(reg[p][FRESH], 2 * PG, 0, PG + 0x10, FRESH, p, 0);
        ok[SPAN] = expect(reg[p][SPAN], 2 * PG, 0, PG - 4, SPAN, p, 0);
        ok[FILER] = expect(reg[p][FILER], PG, 0, -1, FILER, p, 1);
        ok[FILEW] = expect(reg[p][FILEW], PG, PG, 0x20, FILEW, p, 1);
        ok[RO] = expect(reg[p][RO], PG, 2 * PG, -1, RO, p, 1);
        data(d, COW, p);
        ok[COW] = memcmp(reg[p][COW] + 0x30, d, 8) == 0 && reg[p][COW][0] == 0xc0 + p &&
                  reg[p][COW][0x38] == 0xc0 + p;
        ok[HOLE] = 1;
        for (int r = 0; r < NREG; r++) {
            printf("check %d %s %s\n", p, names[r], ok[r] ? "ok" : "bad");
            bad += !ok[r];
        }
    }
    /* the file itself is unchanged */
    if (pread(fd, buf, sizeof(buf), 0) != (ssize_t)sizeof(buf) ||
        !expect(buf, sizeof(buf), 0, -1, 0, 0, 1)) {
        printf("check - file bad\n");
        bad++;
    } else {
        printf("check - file ok\n");
    }
    printf("childstatus %d\n", WIFEXITED(st) ? WEXITSTATUS(st) : 100 + WTERMSIG(st));
    printf("done %d\n", bad);
    fflush(stdout);
    return bad ? 1 : 0;
}
