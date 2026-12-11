/* Owned A64 secure setup for the TZC-400 integration diagnostic. */
.section .text
.global _start
_start:
    b main
.align 8
main:
    mov x0, #0x20000000
    mov w1, #0x5678
    movk w1, #0x1234, lsl #16
    str w1, [x0]                // secure write is permitted
    ldr w2, [x0]                // secure read is permitted
    movz x3, #0x0100
    movk x3, #0xc100, lsl #16
    str w2, [x3]

    mrs x4, scr_el3
    orr x4, x4, #1              // non-secure A32 SVC on exception return
    msr scr_el3, x4
    mov x4, #0x1d3
    msr spsr_el3, x4
    mov x4, #0x200
    msr elr_el3, x4
    eret
