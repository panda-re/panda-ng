/* tests/fastcov.py's program; see fastcov_aarch64.S. The hypercall is out 0x88 (ioperm first), with
 * pandare2's i386 "syscall" convention: ebx MAGIC, ecx the number, edx the argument, edi the pc. */
    .intel_syntax noprefix
    .globl _start
_start:
    mov eax, 101            /* ioperm(0x88, 4, 1) */
    mov ebx, 0x88
    mov ecx, 4
    mov edx, 1
    int 0x80
    mov dword ptr [input], 0        /* fault input's page in (a private copy) for the host */
    mov dword ptr [input + 4], 0
    mov ebx, 0x50616e64     /* hypercall 1 */
    mov eax, ebx
    mov ecx, 1
    lea edx, [input]
    xor esi, esi
    lea edi, [hc1]
hc1:
    out 0x88, eax
    jmp 1f                    /* end the block: the VM stops here, before input is read */
1:
    xor ecx, ecx
    xor ebp, ebp
round:
    bt dword ptr [input], ecx     /* a bit string: bit ecx of the 64-bit input */
    jnc zero
    add ebp, 3              /* bit set */
    jmp next
zero:
    xor ebp, 5              /* bit clear */
next:
    inc ecx
    cmp ecx, 64
    jne round
    mov ebx, 0x50616e64     /* hypercall 2 */
    mov eax, ebx
    mov ecx, 2
    mov edx, ebp
    xor esi, esi
    lea edi, [hc2]
hc2:
    out 0x88, eax
    mov eax, 1              /* exit(0) */
    xor ebx, ebx
    int 0x80
    .data
    .balign 8
input:
    .quad 0
