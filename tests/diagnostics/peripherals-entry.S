.syntax unified
.cpu cortex-a53
.arm
.text
.global _start
_start:
    b reset
    b fail
    b fail
    b fail
    b data_abort
    b fail
    b irq
    b fail
reset:
    cpsid if
    movw r0, #0
    movt r0, #0x2020
    mcr p15, 0, r0, c12, c0, 0
    isb
    cps #0x12
    mov sp, #0x20400000
    cps #0x17
    mov sp, #0x20800000
    cps #0x13
    movw sp, #0
    movt sp, #0x2060
    adr lr, 1f
    b test_main
1:
fail:
    mov r0, #0x20
    adr r1, bad
    svc #0x123456
1:  b 1b
irq:
    push {r0-r3,r12,lr}
    adr lr, 2f
    b test_irq
2:
    pop {r0-r3,r12,lr}
    subs pc, lr, #4
data_abort:
    push {r0,r1,lr}
    mov r0, #0x21000000
    ldr r1, [r0, #8]
    add r1, r1, #1
    str r1, [r0, #8]
    pop {r0,r1,lr}
    subs pc, lr, #4
.align 2
bad: .word 0x20026, 1
