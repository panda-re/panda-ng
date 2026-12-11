/* tests/fastrestore_code.py's code-change program. With an argument: exit(fn()).
 * Without: makes its text page writable and private (writes a byte of fn back), calls fn (1) and
 * makes hypercall 1 (MAGIC, 1, &go, fn()), spins until the host sets go. go == 1: patches fn to
 * return 2 (a store into its own text), calls it and makes hypercall 2 with the result. go == 2
 * (set after a restore to the snapshot taken at hypercall 1): calls fn unpatched, hypercall 3. */
    .intel_syntax noprefix
    .globl _start
_start:
    cmp qword ptr [rsp], 1  /* argc */
    jne exitmode
    mov eax, 173            /* ioperm(0x88, 4, 1): the hypercall is out 0x88 */
    mov edi, 0x88
    mov esi, 4
    mov edx, 1
    syscall
    lea rdi, [rip + fn]     /* mprotect(fn's page, 4096, PROT_READ|PROT_WRITE|PROT_EXEC) */
    and rdi, -4096
    mov esi, 4096
    mov edx, 7
    mov eax, 10
    syscall
    mov al, byte ptr [rip + fn]   /* copy-on-write now: the patch below hits this page */
    mov byte ptr [rip + fn], al
    mov byte ptr [rip + go], 0    /* fault go's page in: the host writes it physically */
    call fn
    mov r10, rax
    mov edi, 0x50616e64     /* hypercall 1 */
    mov eax, edi
    mov esi, 1
    lea rdx, [rip + go]
    lea r8, [rip + hc1]
hc1:
    out 0x88, eax
spin:                       /* until the host has its snapshot and sets go */
    movzx ecx, byte ptr [rip + go]
    test ecx, ecx
    jz spin
    cmp ecx, 2
    je again
    mov byte ptr [rip + fn + 1], 2  /* fn returns 2 */
    call fn
    mov r10, rax
    mov edi, 0x50616e64     /* hypercall 2 */
    mov eax, edi
    mov esi, 2
    lea rdx, [rip + go]
    lea r8, [rip + hc2]
hc2:
    out 0x88, eax
    jmp exit0
again:
    call fn
    mov r10, rax
    mov edi, 0x50616e64     /* hypercall 3 */
    mov eax, edi
    mov esi, 3
    lea rdx, [rip + go]
    lea r8, [rip + hc3]
hc3:
    out 0x88, eax
exit0:
    mov eax, 60             /* exit(0) */
    xor edi, edi
    syscall
exitmode:
    call fn
    mov edi, eax            /* exit(fn()) */
    mov eax, 60
    syscall
fn:
    mov eax, 1
    ret
    .data
go:
    .byte 0
