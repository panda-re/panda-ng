/* tests/blockcov_smp.py's program on ppc: fastcov_aarch64.S's loop without the hypercalls (the
 * input is 0, on the stack), 32 rounds, then exit(0). */
    .globl _start
_start:
    li 3, 0
    stw 3, -16(1)
    lwz 10, -16(1)
    li 11, 0
    li 12, 0
round:
    srw 5, 10, 11
    andi. 5, 5, 1
    beq 0, clear
    addi 12, 12, 3          /* bit set */
    b next
clear:
    xori 12, 12, 6          /* bit clear */
next:
    addi 11, 11, 1
    cmpwi 11, 32
    bne round
    li 3, 0                 /* exit(0) */
    li 0, 1
    sc
