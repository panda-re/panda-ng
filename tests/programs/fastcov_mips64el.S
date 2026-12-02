/* tests/blockcov_smp.py's program on mips64 n64 (both byte orders): fastcov_aarch64.S's loop
 * without the hypercalls (the input is 0, on the stack), 64 rounds, then exit(0). */
    .set noreorder
    .globl _start
_start:
    sd $zero, -8($sp)
    ld $9, -8($sp)
    move $10, $zero
    move $11, $zero
    li $12, 64
round:
    dsrlv $13, $9, $10
    andi $13, $13, 1
    beqz $13, clear
    nop
    daddiu $11, $11, 3      /* bit set */
    b next
    nop
clear:
    xori $11, $11, 6        /* bit clear */
next:
    daddiu $10, $10, 1
    bne $10, $12, round
    nop
    move $a0, $zero         /* exit(0) */
    li $v0, 5058
    syscall
    nop
