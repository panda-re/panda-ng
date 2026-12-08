/* tests/syscall_gaps.py: the old ARM ABI. 32 rounds of "swi 0x900014" (OABI getpid: the number
 * is the immediate) with r7 = 64 (EABI getppid), then exit_group(0) the EABI way. A kernel with
 * OABI_COMPAT runs getpid; one without reads r7 and runs getppid. */
    .arm
    .text
    .globl _start
_start:
    mov r4, #32
1:  mov r7, #64
    swi 0x900014
    subs r4, r4, #1
    bne 1b
    mov r0, #0
    mov r7, #248
    swi 0
