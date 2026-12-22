/* The program for tests/pydbg_symbols.py: calls to unwind, across a PIE and a shared library, built
 * with -O2 and without frame pointers. build.sh makes two files of it: the program, and with -DLIBRARY
 * the library, which the program maps itself (there is no loader), as ld.so would.
 *
 *   main -> frames_outer -> frames_inner (library) -> callback -> [plain | bare] -> middle x3
 *        -> deepest -> read()
 *
 * argv[1]: "plain" puts a function without unwind information in between that keeps a frame
 * pointer, "bare" one that keeps none. */
#include "sys.h"

typedef long (*callback_t)(long);
#define NOINLINE __attribute__((noinline, noclone))

#ifdef LIBRARY
/* a frame of variable size: its caller is found from the frame pointer */
static NOINLINE long frames_inner(long fd, callback_t cb, long n)
{
    volatile char room[n];
    room[n - 1] = 1;
    return cb(fd) + room[n - 1];
}

__attribute__((visibility("default"))) long frames_outer(long fd, callback_t cb)
{
    return frames_inner(fd, cb, 100 + (fd & 15)) + 1;   /* LINE: outer */
}
#else
#pragma GCC visibility push(hidden)     /* no relocations: nothing applies them */
volatile long total;

NOINLINE long deepest(long fd, char *buf)
{
    long n = sc(NR_read, fd, (long)buf, 16, 0, 0, 0);
    total += n;
    return n + 1;
}

NOINLINE long middle(long level, long fd)
{
    char buf[64];
    if (level) {
        long n = middle(level - 1, fd);                 /* LINE: middle */
        __asm__ volatile("" : "+r"(n));                 /* not a loop */
        return n + level;
    }
    buf[0] = 0;
    return deepest(fd, buf) + buf[0];                   /* LINE: deepest */
}

NOINLINE long go(long fd) { return middle(2, fd) * 3; }

long plain(long fd), bare(long fd);
#if defined(__x86_64__)
__asm__(".text\n.type plain, @function\nplain:\n push %rbp\n mov %rsp, %rbp\n call go\n pop %rbp\n ret\n"
        ".size plain, . - plain\n"
        ".type bare, @function\nbare:\n push %rbp\n mov $1234, %ebp\n call go\n pop %rbp\n ret\n"
        ".size bare, . - bare\n");
#else
__asm__(".text\n.type plain, %function\nplain:\n stp x29, x30, [sp, #-16]!\n mov x29, sp\n bl go\n"
        " ldp x29, x30, [sp], #16\n ret\n.size plain, . - plain\n"
        ".type bare, %function\nbare:\n stp x29, x30, [sp, #-16]!\n mov x29, #1234\n bl go\n"
        " ldp x29, x30, [sp], #16\n ret\n.size bare, . - bare\n");
#endif

static long (*through)(long) = 0;

NOINLINE long callback(long fd)
{
    return (through ? through(fd) : go(fd)) * 2;        /* LINE: callback */
}

struct ehdr { unsigned char ident[16]; unsigned short type, machine; u32 version; u64 entry, phoff, shoff;
              u32 flags; unsigned short ehsize, phentsize, phnum; };
struct phdr { u32 type, flags; u64 offset, vaddr, paddr, filesz, memsz, align; };

/* The library's entry point, with its segments mapped at an address the kernel picks. */
static long load(const char *path)
{
    static struct { struct ehdr e; struct phdr p[16]; } h;
    long fd = sc(NR_openat, -100, (long)path, 0, 0, 0, 0), base;
    u64 size = 0;
    int i;
    if (fd < 0 || sc(NR_read, fd, (long)&h, sizeof h, 0, 0, 0) < (long)sizeof h.e)
        return 0;
    for (i = 0; i < h.e.phnum && i < 16; i++)
        if (h.p[i].type == 1 && h.p[i].vaddr + h.p[i].memsz > size)
            size = h.p[i].vaddr + h.p[i].memsz;
    base = sc(NR_mmap, 0, (size + 4095) & ~4095UL, 0, 0x22, -1, 0);
    for (i = 0; i < h.e.phnum && i < 16; i++) {
        struct phdr *p = &h.p[i];
        u64 off = p->vaddr & 4095;
        if (p->type == 1 && p->filesz)
            sc(NR_mmap, base + p->vaddr - off, p->filesz + off,
               (p->flags & 4) >> 2 | (p->flags & 2) | (p->flags & 1) << 2, 0x12, fd, p->offset - off);
        if (p->type == 2)                               /* ld.so reads the dynamic section */
            total += *(volatile char *)(base + p->vaddr);
    }
    return base + h.e.entry;
}

NOINLINE long run(long (*outer)(long, callback_t), long fd)
{
    return outer(fd, callback) + 1;                     /* LINE: main */
}

void _start_c(long *sp)
{
    char **argv = (char **)(sp + 1);
    long (*outer)(long, callback_t) = (void *)load("/tmp/libframes.so");
    long fd = sc(NR_openat, -100, (long)"/dev/zero", 0, 0, 0, 0);
    long nap[2] = { 0, 5000000 };
    if (sp[0] > 1)
        through = argv[1][0] == 'p' ? plain : bare;
    if (!outer || fd < 0)
        sc(NR_exit_group, 1, 0, 0, 0, 0, 0);
    for (;;) {
        total += run(outer, fd);
        sc(NR_nanosleep, (long)nap, 0, 0, 0, 0, 0);
    }
}
#endif
