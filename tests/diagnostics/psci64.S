/* Owned A64 PSCI and secure/nonsecure isolation tests. */
.text
.global _start
_start:
    mov x19, #0x21000000
    adr x0, vectors
    msr vbar_el3, x0
    mov w0, #0x84000000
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
    mov w0, #0x84000000
    smc #0
    cmp w0, #2
    b.ne fail
    mov w0, #3
    movk w0, #0xc400, lsl #16
    mov x1, #1
    adr x2, secondary
    add x2, x2, #2
    mov x3, #0
    smc #0
    cmn w0, #2
    b.ne fail
    mov w0, #3
    movk w0, #0xc400, lsl #16
    mov x1, #1
    adr x2, secondary
    mov x3, #0xef01
    movk x3, #0xabcd, lsl #16
    movk x3, #0x5678, lsl #32
    movk x3, #0x1234, lsl #48
    smc #0
    cbnz w0, fail
wait:
    ldr w0, [x19, #0xc]
    cbz w0, wait
    ldr x0, [x19, #0x10]
    mov x1, #0xef01
    movk x1, #0xabcd, lsl #16
    movk x1, #0x5678, lsl #32
    movk x1, #0x1234, lsl #48
    cmp x0, x1
    b.ne fail
    ldr x0, [x19, #0x18]
    cmp x0, #4              // EL1h
    b.ne fail
    mov w0, #4
    movk w0, #0xc400, lsl #16
    mov x1, #1
    mov x2, #0
    smc #0
    cbnz w0, fail
    mov w0, #1
    str w0, [x19, #0x20]
offwait:
    mov w0, #4
    movk w0, #0xc400, lsl #16
    mov x1, #1
    mov x2, #0
    smc #0
    cmp w0, #1
    b.ne offwait
    ldr w0, [x19, #0x24]
    cbnz w0, fail
    // SMC32 from A64 truncates arguments, but CPU_ON remains A64 EL1.
    str wzr, [x19, #0xc]
    str wzr, [x19, #0x20]
    mov w0, #3
    movk w0, #0x8400, lsl #16
    mov x1, #1
    adr x2, secondary
    mov x3, #0xef01
    movk x3, #0xabcd, lsl #16
    movk x3, #0x5678, lsl #32
    smc #0
    cbnz w0, fail
wait2:
    ldr w0, [x19, #0xc]
    cbz w0, wait2
    ldr x0, [x19, #0x10]
    mov x1, #0xef01
    movk x1, #0xabcd, lsl #16
    cmp x0, x1
    b.ne fail
    mov x0, #0x16600000
    mov w1, #80
    strb w1, [x0]
    mov w0, #8
    movk w0, #0x8400, lsl #16 // genuine SYSTEM_OFF must terminate the process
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
secondary:
    mov x19, #0x21000000
    str x0, [x19, #0x10]
    mrs x1, CurrentEL
    str x1, [x19, #0x18]
    mov w1, #1
    str w1, [x19, #0xc]
swait:
    ldr w1, [x19, #0x20]
    cbz w1, swait
    mov w0, #2
    movk w0, #0x8400, lsl #16
    smc #0
    str w0, [x19, #0x24]
    b fail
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
