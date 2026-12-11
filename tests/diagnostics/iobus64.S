/* Owned SMC context/IOBUS integration, including full A64 error encodings. */
.text
.global _start
.macro clock fn, id, arg=0
    mov w0, #\fn
    movk w0, #0x8200, lsl #16
    mov x1, #\id
    mov x2, #\arg
    smc #0
.endm
_start:
    adr x0, vectors
    msr vbar_el3, x0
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
    mov x19, #0x21000000
    ldr w0, [x19]
    cbnz w0, after_reset
    clock 0x11, 80
    cbnz x0, fail                 // fresh slot zero
    clock 0x13, 80
    cbnz x0, fail
    clock 0x12, 80
    cbnz x0, fail
    clock 0x13, 80
    cmp x0, #1
    b.ne fail
    // PSCI query must not overwrite clock context.
    mov w0, #0
    movk w0, #0x8400, lsl #16
    smc #0
    cmp x0, #2
    b.ne fail
    clock 0x11, 81
    cmp x0, #1
    b.ne fail
    clock 0x13, 160
    cmn x0, #1                   // full sign-extended -1
    b.ne fail
    clock 0x14, 80, 1
    cmn x0, #1
    b.ne fail
    // Parent off; ordinary gate mutation also preserves saved -1.
    clock 6, 11
    cmn x0, #1
    b.ne fail
    clock 0x13, 80
    cmn x0, #2                   // full sign-extended -2
    b.ne fail
    clock 0x12, 80
    cmn x0, #2
    b.ne fail
    clock 5, 11
    cmn x0, #2
    b.ne fail
    clock 0x13, 81               // parent-off disable wrote nothing
    cbnz x0, fail
    clock 4, 16
    mov w1, #0x2000
    movk w1, #0xbebc, lsl #16
    cmp x0, x1                   // GET is zero extended > INT32_MAX
    b.ne fail
    mov w0, #0x14
    movk w0, #0x8200, lsl #16
    mov x1, #80
    mov x2, #1
    movk x2, #1, lsl #32       // full x6 != 1: release, not assert
    smc #0
    mov w1, #0x2000
    movk w1, #0xbebc, lsl #16
    cmp x0, x1
    b.ne fail
    // CPU1 starts with an independent zero slot.
    mov w0, #3
    movk w0, #0xc400, lsl #16
    mov x1, #1
    adr x2, secondary
    mov x3, #0
    smc #0
    cbnz x0, fail
    mov w3, #0xffff
wait_secondary:
    ldr w0, [x19, #4]
    cbnz w0, secondary_done
    subs w3, w3, #1
    b.ne wait_secondary
    b fail
secondary_done:
    cmp w0, #1
    b.ne fail
    // Unsupported sibling returns -1 and preserves the clock slot.
    clock 0x17, 0
    cmn x0, #1
    b.ne fail
    clock 0x14, 80
    mov w1, #0x2000
    movk w1, #0xbebc, lsl #16
    cmp x0, x1
    b.ne fail
    mov w0, #1
    str w0, [x19]
    mov w0, #9
    movk w0, #0x8400, lsl #16
    smc #0
    b fail
after_reset:
    clock 0x14, 159              // saved slots reset to zero
    cbnz x0, fail
    clock 0x13, 81               // bank words reset to zero
    cmp x0, #1
    b.ne fail
    mov x0, #0x16600000
    mov w1, #73
    strb w1, [x0]
    mov w0, #8
    movk w0, #0x8400, lsl #16
    smc #0
    b fail
secondary:
    clock 0x14, 80
    cbnz x0, secondary_fail
    clock 0x13, 160
    cmn x0, #1
    b.ne secondary_fail
    mov x19, #0x21000000
    mov w0, #1
    str w0, [x19, #4]
    b off
secondary_fail:
    mov x19, #0x21000000
    mov w0, #2
    str w0, [x19, #4]
off:
    mov w0, #2
    movk w0, #0x8400, lsl #16
    smc #0
    b off
fail:
    mov x0, #0x20
    adr x1, bad
    hlt #0xf000
    b fail
.align 3
bad: .quad 0x20026, 1
.balign 2048
vectors:
.rept 8
    b fail
    .balign 128
.endr
    b unsupported
    .balign 128
.rept 7
    b fail
    .balign 128
.endr
unsupported:
    mrs x4, esr_el3
    lsr x4, x4, #26
    cmp x4, #0x17
    b.ne fail
    mov w4, #0x17
    movk w4, #0x8200, lsl #16
    cmp x0, x4
    b.ne fail
    mov x4, #0x21000000
    mov w5, #1
    str w5, [x4, #8]
    eret
