# Bare-metal SMP program for malta (-bios: every vCPU starts at the reset vector 0xbfc00000), used
# by tests/smp_cpu_index_mips.py. Each vCPU takes a ticket (ll/sc on phys 0x100; malta's 24Kf
# EBase.CPUNum is 0 on every vCPU) and uses the slot at 0xa0000000 + 16*ticket:
#   slot+0 iterations of its loop, slot+4 times S was entered without a call (t0 == 0),
#   slot+8 ticket + 0x100 once started.
# The loop calls the shared leaf S with t0 = 1; S clears t0 before returning. S sees t0 == 0 only
# if this vCPU's pc was moved to S from outside (another vCPU's block rewrote it).
#
# Built with: llvm-mc -triple=mipsel-unknown-linux -mcpu=mips32r2 -filetype=obj; objcopy -O binary
# -j .text (the bytes are in tests/smp_cpu_index_mips.py).
        .set noreorder
        .text
        .globl start
start:  lui     $s0, 0xa000
1:      ll      $k0, 0x100($s0)
        addiu   $t4, $k0, 1
        sc      $t4, 0x100($s0)
        beqz    $t4, 1b
        nop
        sll     $k1, $k0, 4
        addu    $s1, $s0, $k1
        sw      $zero, 0($s1)
        sw      $zero, 4($s1)
        addiu   $t3, $k0, 0x100
        sw      $t3, 8($s1)
        li      $t0, 0
loop:   li      $t0, 1
        bal     S
        nop
        lw      $t1, 0($s1)
        addiu   $t1, $t1, 1
        sw      $t1, 0($s1)
        b       loop
        nop
S:      bnez    $t0, ok
        nop
        lw      $t2, 4($s1)
        addiu   $t2, $t2, 1
        sw      $t2, 4($s1)
ok:     li      $t0, 0
        jr      $ra
        nop
