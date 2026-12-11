/* Owned direct-load entry only. Never a ROM/LK/secure-monitor implementation.
 * Sources: widepe/rules.mk; aboot.c boot_linux; Linux ARM boot protocol.
 */
.text
.global _start
_start:
    mov x0, #0x17300000
    add x0, x0, #0x1000
    add x0, x0, #0x80
    mov w1, #0xffffffff
    mov x2, #8
1:  str w1, [x0], #4
    subs x2, x2, #1
    b.ne 1b
    mov x0, #0x17300000
    add x0, x0, #0x2000
    mov w1, #255
    str w1, [x0, #4]
    adr x0, vectors
    msr vbar_el3, x0
    mov x0, #3
    msr cnthctl_el2, x0
    msr cntvoff_el2, xzr
    msr hcr_el2, xzr
    mov x0, #0x101
    msr scr_el3, x0
    mov x0, #0x1d3
    msr spsr_el3, x0
    mov x0, #0x20000000
    add x0, x0, #0x8000
    msr elr_el3, x0
    mov x0, #0
    mov w1, #0xffffffff
    mov x2, #0x24000000
    isb
    eret
.balign 2048
vectors:
.rept 16
    b secure_trap
    .balign 128
.endr
secure_trap:
    // Stop rather than return fabricated success from an unknown SMC.
    mrs x20, esr_el3
    mrs x21, elr_el3
    mrs x22, spsr_el3
2:  wfi
    b 2b
