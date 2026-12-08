/* tests/syscall_gaps.py: the legacy vsyscall page. 16 calls of its gettimeofday
 * (0xffffffffff600000) and 16 of its time (0xffffffffff600400), then exit_group(0) through
 * syscall. The kernel emulates them (vsyscall=xonly) without a system call instruction. */
    .text
    .globl _start
_start:
    mov $16, %r12d
1:  lea tv(%rip), %rdi
    xor %esi, %esi
    mov $0xffffffffff600000, %rax
    call *%rax
    dec %r12d
    jnz 1b
    mov $16, %r12d
2:  xor %edi, %edi
    mov $0xffffffffff600400, %rax
    call *%rax
    dec %r12d
    jnz 2b
    xor %edi, %edi
    mov $231, %eax
    syscall
    .data
tv: .quad 0, 0
