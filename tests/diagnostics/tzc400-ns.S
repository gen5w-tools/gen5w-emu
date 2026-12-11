/* Owned A32 REE payload, loaded at 0x200. Data-abort handler is at 0x280. */
.syntax unified
.cpu cortex-a53
.arm
.section .text
.global ns_main
ns_main:
    mov r0, #0x20000000
    movw r3, #0x0100
    movt r3, #0xc100
    mov r4, #0
    mcr p15, 0, r4, c12, c0, 0 @ VBAR = owned A32 vectors
    add r1, r0, #0x1000
    ldr r6, =0xcafebabe
    str r6, [r1]                @ adjacent ordinary RAM stays direct and writable
    ldr r7, [r1]
    str r7, [r3, #0x18]
    ldr r5, [r0]                @ first denied read
    str r5, [r3, #4]
    ldr r5, [r0, #4]            @ second denied read sets overrun
    str r5, [r3, #8]
    ldr r6, =0xdeadbeef
    str r6, [r0]                @ denied write must not commit
    mov r7, #0x5a
    str r7, [r3, #0x10]         @ sequence completed
1:  b 1b

.org 0x80
data_abort:
    mov r1, #0xa5
    str r1, [r3, #0x14]
2:  b 2b
