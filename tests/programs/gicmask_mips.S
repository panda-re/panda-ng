/* tests/gic_vp_mask_mips.py's bare-metal program: the MIPS GIC's local compare interrupt
 * reaches the CPU pin as VP_PEND & VP_MASK, so changing the mask or the compare's pin mapping
 * must change the pin at once.
 *
 * Machine: the configurable machine, one MIPS32 CPU, RAM at 0, a mips-gic (one VP) at
 * 0x1fbc0000. The CPU stays in its reset state (Status.ERL set, IE clear): kuseg is unmapped
 * (virtual = physical) and no exception is taken, so the program only polls Cause. The compare
 * is mapped to GIC pin 0, the CPU's interrupt line 2 (Cause.IP2, bit 10); pin 1 is IP3 (bit 11).
 * Assembled twice: -EB for mips, -EL for mipsel (only word accesses, so the source is the same).
 *
 * Results, words at physical 0x800:
 *  +0x00 state: 1 running, 0x600d when done
 *  +0x04 control: Cause once an unmasked compare expired (or after 2^26 ticks without IP2)
 *  +0x08 Cause right after VP_RMASK of that pending compare
 *  +0x0c VP_PEND after a masked compare expired (bit 1 = compare)
 *  +0x10 Cause before VP_SMASK of the pending compare
 *  +0x14 Cause right after VP_SMASK
 *  +0x18 VP_MASK after VP_SMASK
 *  +0x1c Cause right after VP_COMPARE_MAP moved the pending, unmasked compare to pin 1
 *  +0x20 Cause right after moving it back to pin 0 and VP_RMASK */
    .set mips32r2
    .set noreorder
    .set noat
    .equ GIC, 0x1fbc0000          /* shared section; COUNTER_LO at +0x10 */
    .equ VPL, 0x1fbc8000          /* this VP's local section */
    .equ RES, 0x800
    .equ PEND, 0x04
    .equ MASK, 0x08
    .equ RMASK, 0x0c
    .equ SMASK, 0x10
    .equ CMAP, 0x44
    .equ CMPLO, 0xa0
    .text
    .globl _start
_start:
    li      $s0, GIC
    li      $s2, VPL
    li      $s1, RES
    li      $t0, 1
    sw      $t0, 0x00($s1)
    li      $t0, 0x80000000
    sw      $t0, CMAP($s2)          /* compare -> pin 0 */
    li      $t0, 2
    sw      $t0, SMASK($s2)         /* compare unmasked */
    lui     $t7, 0x10               /* 2^20 ticks: far enough ahead that the store lands first */
    lui     $t8, 0x400              /* 2^26 ticks: give up waiting for the control */
/* control: an unmasked compare raises the pin when it expires */
    lw      $t1, 0x10($s0)
    addu    $t2, $t1, $t7
    sw      $t2, CMPLO($s2)
1:  mfc0    $t0, $13
    andi    $t0, $t0, 0x400
    bnez    $t0, 2f
    nop
    lw      $t3, 0x10($s0)
    subu    $t3, $t3, $t1
    sltu    $t4, $t3, $t8
    bnez    $t4, 1b
    nop
2:  mfc0    $t0, $13
    sw      $t0, 0x04($s1)
    li      $t0, 2
    sw      $t0, RMASK($s2)         /* masked: the pending compare must stop driving the pin */
    mfc0    $t0, $13
    sw      $t0, 0x08($s1)
    lw      $t0, CMPLO($s2)
    sw      $t0, CMPLO($s2)         /* a compare write clears VP_PEND */
/* test: the compare expires while masked, then is unmasked */
    lw      $t1, 0x10($s0)
    addu    $t2, $t1, $t7
    sw      $t2, CMPLO($s2)
3:  lw      $t3, 0x10($s0)          /* wait until counter - compare >= 2^20 */
    subu    $t4, $t3, $t2
    slt     $t6, $t4, $t7
    bnez    $t6, 3b
    nop
    lw      $t0, PEND($s2)
    sw      $t0, 0x0c($s1)
    mfc0    $t0, $13
    sw      $t0, 0x10($s1)
    li      $t0, 2
    sw      $t0, SMASK($s2)         /* pending and unmasked: the pin must rise now */
    mfc0    $t0, $13
    sw      $t0, 0x14($s1)
    lw      $t0, MASK($s2)
    sw      $t0, 0x18($s1)
    li      $t0, 0x80000001
    sw      $t0, CMAP($s2)          /* moved to pin 1: IP2 must drop, IP3 rise */
    mfc0    $t0, $13
    sw      $t0, 0x1c($s1)
    li      $t0, 0x80000000
    sw      $t0, CMAP($s2)
    li      $t0, 2
    sw      $t0, RMASK($s2)         /* back on pin 0, then masked: both must be low */
    mfc0    $t0, $13
    sw      $t0, 0x20($s1)
    li      $t0, 0x600d
    sw      $t0, 0x00($s1)
4:  b       4b
    nop
