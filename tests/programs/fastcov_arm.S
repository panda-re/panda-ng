/* tests/blockcov_smp.py's program on arm: fastcov_aarch64.S's loop without the hypercalls (the
 * input is 0, on the stack), 32 rounds, then exit(0). */
    .syntax unified
    .arm
    .globl _start
_start:
    mov r0, #0
    str r0, [sp, #-8]
    ldr r10, [sp, #-8]
    mov r11, #0
    mov r12, #0
round:
    lsr r3, r10, r11
    tst r3, #1
    beq clear
    add r12, r12, #3        /* bit set */
    b next
clear:
    eor r12, r12, #6        /* bit clear */
next:
    add r11, r11, #1
    cmp r11, #32
    bne round
    mov r0, #0              /* exit(0) */
    mov r7, #1
    svc #0
