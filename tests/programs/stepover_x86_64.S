/* tests/pydbg_over.py's guest program: two processes run the same rounds of work() at the same
 * addresses and stack pointers, until they are killed. r15 is 1 in the parent, 2 in the child.
 * work's own instructions are a straight line, and each enters something: a recursive call,
 * system calls, page faults, a rep, a tail call, jumps made with ret, a loop that waits.
 *
 * With an argument for each vCPU, two processes of two threads each run rounds of mwork() instead:
 * a recursion that moves its thread to the next vCPU at each level, then a vfork, whose child
 * returns at the same place and stack pointer as its parent, in the same memory. r15 is 1 and 2 in
 * the processes' first threads, 5 and 6 in the second ones. */
    .intel_syntax noprefix
    .globl _start
_start:
    jmp main
    .balign 8
    .ascii "STEPOVER"
    .quad work, work_end, fact, fact_ret, tail, tail_ret, thunked, thunked_ret, spin, spin_ret
    .quad flag, leaf, mwork, hop, hop_in, hop_ret, vf_ret, mwork_end
main:
    mov r13, [rsp]
    dec r13                 /* the arguments */
    jnz movers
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

movers:
    mov eax, 13             /* rt_sigaction(SIGCHLD, SIG_IGN): no zombies */
    mov edi, 17
    lea rsi, [rip + ignore]
    xor edx, edx
    mov r10d, 8
    syscall
    mov eax, 57             /* fork */
    syscall
    mov r15d, 1
    test eax, eax
    jnz 1f
    mov r15d, 2
1:  mov eax, 9              /* mmap: the second thread's stack */
    xor edi, edi
    mov esi, 0x4000
    mov edx, 3
    mov r10d, 0x22
    mov r8, -1
    xor r9d, r9d
    syscall
    lea rsi, [rax + 0x4000]
    mov eax, 56             /* clone(VM|FS|FILES|SIGHAND|THREAD|SYSVSEM, stack) */
    mov edi, 0x50f00
    xor edx, edx
    xor r10d, r10d
    xor r8d, r8d
    syscall
    xor r12d, r12d          /* the vCPU it is on */
    test eax, eax
    jnz 2f
    or r15d, 4
2:  call mwork
    jmp 2b

mwork:
    mov edi, 2
    call hop
hop_ret:
    call vf
vf_ret:
    test eax, eax
    jz 9f
mwork_end:
    ret
9:  mov eax, 60             /* the vfork's child: exit */
    xor edi, edi
    syscall

hop:
    call move
    test edi, edi
    jz 1f
    push rdi
    dec edi
    call hop
hop_in:
    pop rdi
1:  ret

move:                       /* sched_setaffinity: to the next vCPU */
    push rdi
    inc r12d
    cmp r12d, r13d
    jb 1f
    xor r12d, r12d
1:  mov ecx, r12d
    mov eax, 1
    shl eax, cl
    call affinity
    pop rdi
    ret
affinity:                   /* rax: the mask */
    push rax
    mov eax, 203
    xor edi, edi
    mov esi, 8
    mov rdx, rsp
    syscall
    pop rax
    ret

vf:                         /* any vCPU from here on, for the child as well */
    mov rax, -1
    call affinity
    mov eax, 58
    syscall
    ret

    .data
    .balign 8
ignore: .quad 1, 0, 0, 0
    .balign 8
flag: .quad 0
