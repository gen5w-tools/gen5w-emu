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
    b fail
    b fail
    b irq
    b fail
reset:
    cpsid if
    movw r0,#0
    movt r0,#0x2020
    mcr p15,0,r0,c12,c0,0
    isb
    cps #0x12
    mov sp,#0x20400000
    cps #0x13
    mov sp,#0x20800000
    adr lr,1f
    b test_main
1:
fail:
    mov r0,#0x20
    adr r1,bad
    svc #0x123456
2:  b 2b
irq:
    push {r0-r3,r12,lr}
    adr lr,3f
    b test_irq
3:  pop {r0-r3,r12,lr}
    subs pc,lr,#4
bad: .word 0x20026,99
.org 0x1000
secondary:
    cpsid if
    mov r4,r0
    movw r0,#0
    movt r0,#0x2020
    mcr p15,0,r0,c12,c0,0
    isb
    cps #0x12
    mov sp,#0x20400000
    cps #0x13
    mov sp,#0x20c00000
    mov r0,r4
    adr lr,4f
    b test_secondary
4:  b fail
.org 0x1800
.thumb
.thumb_func
thumb_secondary:
    movw r1,#0x0040
    movt r1,#0x2100
    str r0,[r1]
    mrs r0,cpsr
    str r0,[r1,#4]
    movw r0,#2
    movt r0,#0x8400
    .arch_extension sec
    smc #0
    movs r0,#1
    str r0,[r1,#8] /* CPU_OFF must never return */
1:  b 1b
.arm
