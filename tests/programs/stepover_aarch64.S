/* tests/pydbg_over.py's guest program: see stepover_x86_64.S. x28 is 1 in the parent, 2 in the
 * child. There are no jumps made with ret here: thunked is a second tail call. */
    .globl _start
_start:
    b main
    .balign 8
    .ascii "STEPOVER"
    .quad work, work_end, fact, fact_ret, tail, tail_ret, thunked, thunked_ret, spin, spin_ret
    .quad flag, leaf
main:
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

    .data
    .balign 8
flag: .quad 0
