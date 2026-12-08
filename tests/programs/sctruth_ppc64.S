/* tests/syscall_truth.py's ppc64 program: system calls through scv 0 (the kernel returns an error
 * as -errno in r3, CR0.SO not set), with sc 0 calls between them. 64 rounds of: getpid (20) by
 * scv, write(-1, 0, 0) (4: -EBADF) by scv, getppid (64) by sc; then exit_group(0) (234) by scv. */
    .machine power9
    .abiversion 2
    .text
    .globl _start
_start:
    li 14, 64
1:  li 0, 20
    scv 0
    li 0, 4
    li 3, -1
    li 4, 0
    li 5, 0
    scv 0
    li 0, 64
    sc
    addi 14, 14, -1
    cmpdi 14, 0
    bne 1b
    li 0, 234
    li 3, 0
    scv 0
