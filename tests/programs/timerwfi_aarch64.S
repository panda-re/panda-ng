/* tests/timer_loadvm.py's guest: bare metal on -M virt (GICv2), EL1, every interrupt masked.
 * It routes the virtual timer's PPI (27) through the GIC to the CPU and sets the timer to have
 * fired already (CVAL 0, enabled, unmasked): the CPU's IRQ line stays high and, with PSTATE.I set,
 * is never taken. Each WFI in "loop" then wakes at once, and "loop" counts its passes in "count".
 * When the host sets "park", the program turns the GIC distributor and the timer off (both lines
 * go low), sets "parked" and spins in "park". */
    .globl _start
_start:
    msr daifset, #0xf
    ldr x1, =0x08000000         /* GICD */
    mov w2, #1
    str w2, [x1]                /* GICD_CTLR: forward interrupts */
    mov w2, #(1 << 27)
    str w2, [x1, #0x100]        /* GICD_ISENABLER0: PPI 27, the virtual timer */
    ldr x3, =0x08010000         /* GICC */
    mov w2, #0xf0
    str w2, [x3, #4]            /* GICC_PMR */
    mov w2, #1
    str w2, [x3]                /* GICC_CTLR: signal interrupts to the CPU */
    msr cntv_cval_el0, xzr
    mov x2, #1
    msr cntv_ctl_el0, x2        /* enabled, unmasked, CVAL passed: ISTATUS and the line go high */
    isb
    adr x4, count
    adr x5, park_flag
loop:
    wfi                         /* the pending (masked) IRQ wakes it */
    ldr x6, [x4]
    add x6, x6, #1
    str x6, [x4]
    ldr w7, [x5]
    cbz w7, loop
    str wzr, [x1]               /* GICD_CTLR: off, the CPU's IRQ line goes low */
    msr cntv_ctl_el0, xzr       /* the timer off, its line to the GIC goes low */
    isb
    adr x8, parked
    mov w2, #1
    str w2, [x8]
park:
    b park
    .ltorg
    .balign 8
count:
    .quad 0
park_flag:
    .word 0
parked:
    .word 0
