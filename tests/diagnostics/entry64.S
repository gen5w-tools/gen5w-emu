/* Owned diagnostic EL3 -> nonsecure A32 entry; NOT a BootROM replacement. */
.text
.global _start
_start:
    mrs x1, mpidr_el1
    and x1, x1, #3
    cbnz x1, secondary
    mov x2, #0xa0000000
    movk x2, #1, lsl #32
    mov w3, #0x5a
    str w3, [x2]
    ldr w4, [x2]
    cmp w3, w4
    b.ne failure
    mov x0, #0x17300000
    add x0, x0, #0x1000
    add x0, x0, #0x80
    mov w1, #0xffffffff
    mov x2, #8
1:  str w1, [x0], #4         // diagnostic GIC groups, including device SPIs
    subs x2, x2, #1
    b.ne 1b
    mov x0, #0x17300000
    add x0, x0, #0x2000
    mov w1, #255
    str w1, [x0, #4]         // allow NS PMR programming across security boundary
    mov x0, #3
    msr cnthctl_el2, x0
    msr cntvoff_el2, xzr
    msr hcr_el2, xzr
    mov x0, #0x101
    msr scr_el3, x0
    mov x0, #0x1d3
    msr spsr_el3, x0
    mov x0, #0x20200000
    msr elr_el3, x0
    isb
    eret
secondary:
    wfi
    b secondary
failure:
    mov x0, #0x20
    adr x1, bad
    hlt #0xf000
.align 3
bad: .quad 0x20026, 1
