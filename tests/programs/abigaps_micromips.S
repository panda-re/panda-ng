/* tests/syscall_gaps.py: system calls from microMIPS code (o32): 32 getpid (4020), then
 * exit_group(0) (4246). */
    .set micromips
    .set noreorder
    .text
    .globl _start
    .ent _start
_start:
    li $16, 32
1:  li $2, 4020
    syscall
    addiu $16, $16, -1
    bnez $16, 1b
    nop
    li $4, 0
    li $2, 4246
    syscall
    .end _start
