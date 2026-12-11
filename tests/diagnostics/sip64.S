/* Stateless chip-info replies, SMC32 width, secure isolation and unsupported replies. */
.text
.global _start
.macro sip fn, selector=0
    mov w0, #\fn
    movk w0, #0x8200, lsl #16
    mov x1, #\selector
    smc #0
.endm
.macro rejected fn, selector=0
    mov w20, #\fn
    movk w20, #0x8200, lsl #16
    mov x0, x20
    mov x1, #\selector
    smc #0
    cmn x0, #1
    b.ne fail
    cmp x1, #\selector
    b.ne fail
.endm
_start:
    adr x0, vectors
    msr vbar_el3, x0
    mov x21, #0
    sip 0x7000             // EL3 call must take an architectural exception
    cmp x21, #1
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
    mov x2, #-1
    mov x3, #-1
    mov x4, #-1
    sip 0x7000, 7
    cmp x0, #1
    b.ne fail
    cmp x1, #7
    b.ne fail
    cmn x2, #1
    b.ne fail
    cmn x3, #1
    b.ne fail
    cmn x4, #1
    b.ne fail
    // SMC32 selector uses low32; all four result registers are zero-extended.
    mov w0, #0xff03
    movk w0, #0x8200, lsl #16
    mov x1, #0x100000000
    mov x2, #-1
    mov x3, #-1
    smc #0
    cbnz x0, fail
    cmp x1, #1
    b.ne fail
    cmp x2, #26
    b.ne fail
    mov w5, #0x5a33
    movk w5, #0x091a, lsl #16
    cmp x3, x5
    b.ne fail
    cmn x4, #1
    b.ne fail
    sip 0xff03, 1
    orr x5, x0, x1
    orr x5, x5, x2
    orr x5, x5, x3
    cbnz x5, fail
    mov x2, #-1
    mov x3, #-1
    sip 0xff03, 2
    orr x5, x0, x1
    orr x5, x5, x2
    orr x5, x5, x3
    cbnz x5, fail
    rejected 0x003f        // unsupported clock FID (both clock opt-in states)
    rejected 0x0004, 255   // unsupported clock ID
    rejected 0x7001        // CHIP_NAME
    rejected 0x7002        // CHIP_ID
    rejected 0x2000        // watchdog setup
    rejected 0x2001        // watchdog start
    rejected 0x2002        // watchdog stop
    rejected 0x2003        // watchdog ping
    rejected 0x2004        // watchdog get status
    rejected 0xd000        // crypto TRNG
    rejected 0xff03, 3     // unrecovered version selector
    // The driver's CALLS_UID uses owner TRUSTED_OS_END (63), not owner 50.
    mov w0, #0xff01
    movk w0, #0xbf00, lsl #16
    smc #0
    cmn x0, #1
    b.ne fail
    // Unclaimed OP-TEE, unrelated FIDs and SMC64 aliases return full-width -1.
    mov w0, #1
    movk w0, #0xb200, lsl #16
    mov x1, #0x1234
    mov x2, #0x5678
    mov x3, #0x9abc
    smc #0
    cmn x0, #1
    b.ne fail
    mov x5, #0x1234
    cmp x1, x5
    b.ne fail
    mov x5, #0x5678
    cmp x2, x5
    b.ne fail
    mov x5, #0x9abc
    cmp x3, x5
    b.ne fail
    mov w0, #0x5678
    movk w0, #0x1234, lsl #16
    smc #0
    cmn x0, #1
    b.ne fail
    mov w20, #0x7000
    movk w20, #0xc200, lsl #16
    mov x0, x20
    smc #0
    cmn x0, #1
    b.ne fail
    cmp x21, #1
    b.ne fail
    mov x0, #0x16600000
    mov w1, #83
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
    b secure_smc
    .balign 128
.rept 3
    b fail
    .balign 128
.endr
    b unsupported
    .balign 128
.rept 7
    b fail
    .balign 128
.endr
secure_smc:
    mrs x5, esr_el3
    lsr x5, x5, #26
    cmp x5, #0x17
    b.ne fail
    add x21, x21, #1
    eret
unsupported:
    mrs x5, esr_el3
    lsr x5, x5, #26
    cmp x5, #0x17
    b.ne fail
    cmp x0, x20
    b.ne fail
    add x21, x21, #1
    eret
