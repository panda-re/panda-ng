/* tests/blockcov_smp.py's program on ppc64 (both byte orders): fastcov_aarch64.S's loop without
 * the hypercalls (the input is 0, on the stack), 64 rounds, then exit(0). ELFv2 (the kernel
 * otherwise takes the entry for an ELFv1 function descriptor). */
    .abiversion 2
    .globl _start
_start:
    li 3, 0
    std 3, -16(1)
    ld 10, -16(1)
    li 11, 0
    li 12, 0
round:
    srd 5, 10, 11
    andi. 5, 5, 1
    beq 0, clear
    addi 12, 12, 3          /* bit set */
    b next
clear:
    xori 12, 12, 6          /* bit clear */
next:
    addi 11, 11, 1
    cmpdi 11, 64
    bne round
    li 3, 0                 /* exit(0) */
    li 0, 1
    sc
