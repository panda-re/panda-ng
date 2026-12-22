/* tests/pydbg_over.py's guest program: see stepover_x86_64.S. x28 is 1 in the parent, 2 in the
 * child. There are no jumps made with ret here: thunked is a second tail call.
 * x28 is 5 and 6 in mwork()'s second threads. */
    .globl _start
_start:
    b main
    .balign 8
    .ascii "STEPOVER"
    .quad work, work_end, fact, fact_ret, tail, tail_ret, thunked, thunked_ret, spin, spin_ret
    .quad flag, leaf, mwork, hop, hop_in, hop_ret, vf_ret, mwork_end
main:
    ldr x25, [sp]
    subs x25, x25, 1        /* the arguments */
    b.ne movers
    mov x8, 222             /* mmap(0, 0x40000, PROT_READ|PROT_WRITE, MAP_PRIVATE|MAP_ANONYMOUS, -1, 0) */
    mov x0, 0
    mov x1, 0x40000
    mov x2, 3
    mov x3, 0x22
    mov x4, -1
    mov x5, 0
    svc 0
    mov x27, x0
    mov x8, 220             /* clone(SIGCHLD): fork */
    mov x0, 17
    mov x1, 0
    mov x2, 0
    mov x3, 0
    mov x4, 0
    svc 0
    mov x28, 1
    cbnz x0, 1f
    mov x28, 2
1:  adrp x26, flag
    add x26, x26, :lo12:flag
    str wzr, [x26]
2:  bl work
    b 2b

work:
    stp x29, x30, [sp, -16]!
    mov x0, 5
    bl fact
    mov x8, 124             /* sched_yield: the other process runs */
    svc 0
    mov x8, 233             /* madvise(x27, 0x40000, MADV_DONTNEED): the next writes fault */
    mov x0, x27
    mov x1, 0x40000
    mov x2, 4
    svc 0
    str w8, [x27]
    add x9, x27, 0x20, lsl 12
    stp x8, x9, [x9]
    bl tail
tail_ret:
    bl thunked
thunked_ret:
    bl spin
spin_ret:
    nop
    ldp x29, x30, [sp], 16
work_end:
    ret

fact:                       /* x0 = x0!, one frame for each */
    cbz x0, 1f
    stp x0, x30, [sp, -16]!
    sub x0, x0, 1
    bl fact
fact_ret:
    ldp x1, x30, [sp], 16
    mul x0, x0, x1
    ret
1:  mov x0, 1
    ret

tail:
    nop
    b leaf
leaf:
    mov x9, 7
    ret

thunked:
    adr x9, leaf
    br x9

spin:                       /* while flag is 1 */
    yield
    ldr w9, [x26]
    cmp w9, 1
    b.eq spin
    ret

movers:
    mov x8, 134             /* rt_sigaction(SIGCHLD, SIG_IGN): no zombies */
    mov x0, 17
    adrp x1, ignore
    add x1, x1, :lo12:ignore
    mov x2, 0
    mov x3, 8
    svc 0
    mov x8, 220             /* clone(SIGCHLD): fork */
    mov x0, 17
    mov x1, 0
    mov x2, 0
    mov x3, 0
    mov x4, 0
    svc 0
    mov x28, 1
    cbnz x0, 1f
    mov x28, 2
1:  mov x8, 222             /* mmap: the second thread's stack */
    mov x0, 0
    mov x1, 0x10000
    mov x2, 3
    mov x3, 0x22
    mov x4, -1
    mov x5, 0
    svc 0
    add x1, x0, 0x10, lsl 12
    mov x8, 220             /* clone(VM|FS|FILES|SIGHAND|THREAD|SYSVSEM, stack) */
    mov x0, 0x0f00
    movk x0, 5, lsl 16
    mov x2, 0
    mov x3, 0
    mov x4, 0
    svc 0
    mov x24, 0              /* the vCPU it is on */
    cbnz x0, 2f
    orr x28, x28, 4
2:  bl mwork
    b 2b

mwork:
    stp x29, x30, [sp, -16]!
    mov x0, 2
    bl hop
hop_ret:
    bl vf
vf_ret:
    cbz x0, 9f
    ldp x29, x30, [sp], 16
mwork_end:
    ret
9:  mov x8, 93              /* the vfork's child: exit */
    svc 0

hop:
    stp x0, x30, [sp, -16]!
    add x24, x24, 1
    cmp x24, x25
    csel x24, x24, xzr, lo
    mov x9, 1
    lsl x9, x9, x24
    bl affinity
    ldr x0, [sp]
    cbz x0, 1f
    sub x0, x0, 1
    bl hop
hop_in:
    nop
1:  ldp x0, x30, [sp], 16
    ret

affinity:                   /* sched_setaffinity: x9 is the mask */
    str x9, [sp, -16]!
    mov x8, 122
    mov x0, 0
    mov x1, 8
    mov x2, sp
    svc 0
    add sp, sp, 16
    ret

vf:                         /* any vCPU from here on, for the child as well */
    mov x10, x30
    mov x9, -1
    bl affinity
    mov x8, 220             /* clone(VFORK|VM|SIGCHLD): vfork */
    mov x0, 0x4111
    mov x1, 0
    mov x2, 0
    mov x3, 0
    mov x4, 0
    svc 0
    ret x10

    .data
    .balign 8
ignore: .quad 1, 0, 0, 0
    .balign 8
flag: .quad 0
