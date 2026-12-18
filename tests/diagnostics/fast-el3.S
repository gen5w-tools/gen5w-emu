/* Owned EL3 diagnostic. The nonsecure AArch32 payload checks its output. */
.text
    mov w4, #8193
    mov w5, #0
.Lloop:
    add w5, w5, #7
    subs w4, w4, #1
    b.ne .Lloop
    mrs x7, nzcv
    mov w4, #11
.Lcbnz:
    add w5, w5, #4
    sub w4, w4, #1
    cbnz w4, .Lcbnz

    adr x15, .Lpatch
    blr x15
    adr x9, .Lpatch
    mov w10, #0x00a5
    movk w10, #0x1100, lsl #16   // add w5, w5, #0
    add w10, w10, #0x400        // add w5, w5, #1
    str w10, [x9]
    dc cvau, x9
    dsb ish
    ic ivau, x9
    dsb ish
    isb
    blr x15

    // The conditional edge skips a TCG-handled BRK on the taken path.
    b .Lbranch_test
.Lbranch_test:
    mov x11, #4
    tbz x11, #0, .Lbranch_taken
    brk #0
.Lbranch_taken:
    add w5, w5, #2
    b .Lbranch_join
    brk #0
.Lbranch_join:
    mov sp, #0x1000
    add sp, sp, #0x30
    mov x12, sp
    adr x10, .Lcall_test
    br x10

.org 0x100
.Lcall_test:
    mov w16, #5
    bl .Lleaf
    add w5, w5, w16
    b .Lafter_call
.Lleaf:
    add w16, w16, #1
    ret
.Lafter_call:

    // Vector logical instructions run with the QEMU monitor's SIMD enabled.
    msr cptr_el3, xzr
    isb
    movi v0.16b, #0xcc
    movi v1.16b, #0x66
    adr x10, .Lsimd
    br x10

.org 0x180
.Lsimd:
    eor v2.16b, v0.16b, v1.16b
    bic v2.16b, v2.16b, v1.16b
    orr v2.16b, v2.16b, v0.16b
    eor v2.16b, v2.16b, v1.16b
    and v3.8b, v2.8b, v0.8b
    orr v3.8b, v3.8b, v3.8b
    umov w13, v3.b[0]
    umov w14, v3.b[15]        // Q=0 clears the high half
    mov x8, #0x20300000
    stp w5, w7, [x8]
    stp w12, w13, [x8, #8]
    str w14, [x8, #16]

    msr hcr_el2, xzr
    mov x0, #0x101
    msr scr_el3, x0
    mov x0, #0x1d3
    msr spsr_el3, x0
    mov x0, #0x20200000
    msr elr_el3, x0
    isb
    eret
.org 0x220
.Lpatch:
    add w5, w5, #2             // replaced by the guest after the first call
    add w5, w5, #3
    eor w5, w5, #0x80
    eor w5, w5, #0x80
    add w5, w5, #7
    sub w5, w5, #7
    ret
