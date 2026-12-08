/* tests/syscall_gaps.py: system calls from Thumb code, SVC inside IT blocks. 32 rounds of
 * getpid (20) through "it eq; svceq #0" (taken) and getppid (64) through "it ne; svcne #0"
 * (taken), then "it ne; svcne #0" with Z set (not taken: no call), then exit_group(0). */
    .syntax unified
    .arch armv7-a
    .thumb
    .text
    .globl _start
    .thumb_func
_start:
    movs r4, #32
1:  movs r7, #20
    cmp r4, r4
    it eq
    svceq #0
    movs r7, #64
    cmp r4, #0
    it ne
    svcne #0
    movs r7, #64
    cmp r4, r4
    it ne
    svcne #0
    subs r4, #1
    bne 1b
    movs r0, #0
    movs r7, #248
    svc #0
