/* Owned A64 PSCI and secure/nonsecure isolation tests. */
.text
.global _start
_start:
    mov x19, #0x21000000
    adr x0, vectors
    msr vbar_el3, x0
    mov w0, #4
    movk w0, #0x8200, lsl #16
    smc #0                  // EL3 must take architectural SMC exception, not be intercepted
    ldr w0, [x19, #0x40]
    cmp w0, #1
    b.ne fail
    mov x0, #0x501
    msr scr_el3, x0
    mov x0, #0x80000000
    msr hcr_el2, x0
    mov x0, #0x3c5
    msr spsr_el3, x0
    adr x0, primary
    msr elr_el3, x0
    eret
primary:
    // Captured old monitor 0.1.26: SMC32 INIT returns 0, 1, 26 in a0..a2.
    // Full-width comparisons prove zero extension; a3 and x4 stay untouched.
    mov w0, #0
    movk w0, #0x8200, lsl #16
    mov x1, #-1
    mov x2, #-1
    mov x3, #-1
    mov x4, #-1
    smc #0
    cbnz x0, fail
    cmp x1, #1
    b.ne fail
    cmp x2, #26
    b.ne fail
    cmn x3, #1
    b.ne fail
    cmn x4, #1
    b.ne fail
    // High x0 bits must not alias the exact SMC32 FID through truncation.
    mov x0, #0
    movk x0, #0x8200, lsl #16
    movk x0, #1, lsl #32
    mov x1, #-1
    smc #0
    cmn x0, #1
    b.ne fail
    cmn x1, #1
    b.ne fail
    mov w0, #4
    movk w0, #0x8200, lsl #16
    mov x1, #0
    movk x1, #0xabcd, lsl #32  // SMC32 truncates id
    smc #0
    mov w1, #0x3e80
    movk w1, #0x566d, lsl #16  // 1450000000
    cmp x0, x1
    b.ne fail
    mov w0, #4
    movk w0, #0x8200, lsl #16
    mov x1, #14
    movk x1, #0xabcd, lsl #32  // reserved GET also uses SMC32 truncation
    mov x2, #-1
    mov x3, #-1
    smc #0
    cbnz x0, fail              // full x0 must be zero, not just w0
    mov w0, #7
    movk w0, #0x8200, lsl #16
    mov x1, #16
    movk x1, #0xabcd, lsl #32  // MEM_PHY gate uses SMC32 truncation
    smc #0
    cmp x0, #1                // full zero-extended result
    b.ne fail
    mov w0, #4
    movk w0, #0x8200, lsl #16
    mov x1, #16
    movk x1, #0xabcd, lsl #32
    mov x2, #-1
    mov x3, #-1
    smc #0
    mov w1, #0x2000
    movk w1, #0xbebc, lsl #16 // 3200000000, unsigned full x0 result
    cmp x0, x1
    b.ne fail
    mov w0, #8
    movk w0, #0x8200, lsl #16
    mov x1, #1
    movk x1, #0xabcd, lsl #32
    mov x2, #1
    movk x2, #0xabcd, lsl #32
    mov w3, #0x8d80
    movk w3, #0x5b, lsl #16   // 6000000
    movk x3, #0xabcd, lsl #32
    smc #0
    cbnz x0, fail
    mov w0, #9
    movk w0, #0x8200, lsl #16
    mov x1, #1
    smc #0
    mov w1, #0x8d80
    movk w1, #0x5b, lsl #16
    cmp x0, x1
    b.ne fail
    mov x0, #0x16600000
    mov w1, #67
    strb w1, [x0]
    mov w0, #8
    movk w0, #0x8400, lsl #16
    smc #0
fail:
    mov x0, #0x20
    adr x1, bad
    hlt #0xf000
    b fail
.align 3
bad: .quad 0x20026, 1
.balign 2048
vectors:
.rept 4
    b fail
    .balign 128
.endr
    b secure_smc          // current EL, SPx synchronous
    .balign 128
.rept 11
    b fail
    .balign 128
.endr
secure_smc:
    mrs x0, esr_el3
    lsr x0, x0, #26
    cmp x0, #0x17
    b.ne fail
    mov w0, #1
    str w0, [x19, #0x40]
    mrs x0, elr_el3
    msr elr_el3, x0
    eret
