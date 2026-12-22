/* tests/pydbg_over.py's guest program: two processes run the same rounds of work() at the same
 * addresses and stack pointers, until they are killed. r15 is 1 in the parent, 2 in the child.
 * work's own instructions are a straight line, and each enters something: a recursive call,
 * system calls, page faults, a rep, a tail call, jumps made with ret, a loop that waits. */
    .intel_syntax noprefix
    .globl _start
_start:
    jmp main
    .balign 8
    .ascii "STEPOVER"
    .quad work, work_end, fact, fact_ret, tail, tail_ret, thunked, thunked_ret, spin, spin_ret
    .quad flag, leaf
main:
    mov eax, 9              /* mmap(0, 0x4000, PROT_READ|PROT_WRITE, MAP_PRIVATE|MAP_ANONYMOUS, -1, 0) */
    xor edi, edi
    mov esi, 0x4000
    mov edx, 3
    mov r10d, 0x22
    mov r8, -1
    xor r9d, r9d
    syscall
    mov r14, rax
    mov eax, 57             /* fork */
    syscall
    mov r15d, 1
    test eax, eax
    jnz 1f
    mov r15d, 2
1:  mov dword ptr [rip + flag], 0
2:  call work
    jmp 2b

work:
    mov edi, 5
    call fact
fact_out:
    mov eax, 24             /* sched_yield: the other process runs */
    syscall
    mov eax, 28             /* madvise(r14, 0x4000, MADV_DONTNEED): the next writes fault */
    mov rdi, r14
    mov esi, 0x4000
    mov edx, 4
    syscall
    mov dword ptr [r14], 1
    lea rdi, [r14 + 0x1000]
    mov ecx, 0x2800
    rep stosb
    call tail
tail_ret:
    call thunked
thunked_ret:
    call spin
spin_ret:
    nop
work_end:
    ret

fact:                       /* rax = edi!, one frame for each */
    mov eax, 1
    test edi, edi
    jz 1f
    push rdi
    dec edi
    call fact
fact_ret:
    pop rdi
    imul rax, rdi
1:  ret

tail:
    push rbx
    pop rbx
    jmp leaf
leaf:
    mov ebx, 7
    ret

thunked:                    /* jumps to leaf as a retpoline does, by way of a ret of its own */
    push rbx
    pop rbx
    lea r11, [rip + 1f]
    push r11
    ret
    int3
1:  lea r11, [rip + leaf]
    call 3f
2:  pause
    lfence
    jmp 2b
3:  mov [rsp], r11
    ret

spin:                       /* while flag is 1 */
    pause
    cmp dword ptr [rip + flag], 1
    je spin
    ret

    .data
    .balign 8
flag: .quad 0
