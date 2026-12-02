/* tests/fastcov.py's program; see fastcov_aarch64.S. The hypercall is cpucfg $r0, $r0. */
    .globl _start
_start:
    la.local $t0, input
    st.d $zero, $t0, 0      /* fault input's page in (a private copy) for the host to write */
    lu12i.w $a0, 0x50616    /* hypercall 1 */
    ori $a0, $a0, 0xe64
    move $a7, $a0
    addi.d $a1, $zero, 1
    la.local $a2, input
    move $a3, $zero
    la.local $a4, hc1
hc1:
    .4byte 0x00006c00
    b 1f                    /* end the block: the VM stops here, before input is read */
1:
    la.local $t0, input
    ld.d $s1, $t0, 0
    move $s2, $zero
    move $s3, $zero
    addi.d $s4, $zero, 64
round:
    srl.d $t1, $s1, $s2
    andi $t1, $t1, 1
    beqz $t1, bitclear
    addi.d $s3, $s3, 3      /* bit set */
    b next
bitclear:
    xori $s3, $s3, 5        /* bit clear */
next:
    addi.d $s2, $s2, 1
    bne $s2, $s4, round
    lu12i.w $a0, 0x50616    /* hypercall 2 */
    ori $a0, $a0, 0xe64
    move $a7, $a0
    addi.d $a1, $zero, 2
    move $a2, $s3
    move $a3, $zero
    la.local $a4, hc2
hc2:
    .4byte 0x00006c00
    move $a0, $zero         /* exit(0) */
    addi.d $a7, $zero, 93
    syscall 0
    .data
    .balign 8
input:
    .quad 0
