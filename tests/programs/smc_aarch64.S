/* tests/fastrestore_code.py's code-change program; see smc_x86_64.S. */
    .globl _start
_start:
    ldr x9, [sp]            /* argc */
    cmp x9, #1
    b.ne exitmode
    adr x0, fn              /* mprotect(fn's page, 4096, PROT_READ|PROT_WRITE|PROT_EXEC) */
    and x0, x0, #~0xfff
    mov x1, #4096
    mov x2, #7
    mov x8, #226
    svc #0
    adr x10, fn             /* copy-on-write now: the patch below hits this page */
    ldr w11, [x10]
    str w11, [x10]
    adr x10, go             /* fault go's page in: the host writes it physically */
    strb wzr, [x10]
    bl sync
    bl fn
    mov x3, x0
    movz x0, #0x6e64        /* hypercall 1 */
    movk x0, #0x5061, lsl #16
    mov x8, x0
    mov x1, #1
    adr x2, go
    adr x4, hc1
hc1:
    .inst 0xd500501f
    adr x10, go
spin:                       /* until the host has its snapshot and sets go */
    ldrb w11, [x10]
    cbz w11, spin
    cmp w11, #2
    b.eq again
    adr x10, fn             /* fn returns 2: movz w0, #2 */
    movz w11, #0x0040
    movk w11, #0x5280, lsl #16
    str w11, [x10]
    bl sync
    bl fn
    mov x3, x0
    movz x0, #0x6e64        /* hypercall 2 */
    movk x0, #0x5061, lsl #16
    mov x8, x0
    mov x1, #2
    adr x2, go
    adr x4, hc2
hc2:
    .inst 0xd500501f
    b exit0
again:
    bl fn
    mov x3, x0
    movz x0, #0x6e64        /* hypercall 3 */
    movk x0, #0x5061, lsl #16
    mov x8, x0
    mov x1, #3
    adr x2, go
    adr x4, hc3
hc3:
    .inst 0xd500501f
exit0:
    mov x0, #0              /* exit(0) */
    mov x8, #93
    svc #0
exitmode:
    bl fn
    mov x8, #93             /* exit(fn()) */
    svc #0
sync:                       /* make the store to fn visible to instruction fetch */
    adr x10, fn
    dc cvau, x10
    dsb ish
    ic ivau, x10
    dsb ish
    isb
    ret
fn:
    movz w0, #1
    ret
    .data
go:
    .byte 0
