/* tests/blockcov_smp.py's program on mips o32 (both byte orders): fastcov_aarch64.S's loop
 * without the hypercalls (the input is 0, on the stack), 32 rounds, then exit(0). */
    .set noreorder
    .globl _start
_start:
    sw $zero, -8($sp)
    lw $t1, -8($sp)
    move $t2, $zero
    move $t3, $zero
    li $t4, 32
round:
    srlv $t5, $t1, $t2
    andi $t5, $t5, 1
    beqz $t5, clear
    nop
    addiu $t3, $t3, 3       /* bit set */
    b next
    nop
clear:
    xori $t3, $t3, 6        /* bit clear */
next:
    addiu $t2, $t2, 1
    bne $t2, $t4, round
    nop
    move $a0, $zero         /* exit(0) */
    li $v0, 4001
    syscall
    nop
