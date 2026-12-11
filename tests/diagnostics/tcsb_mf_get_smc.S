/* Owned ID-7 GET_SECUREIMAGE + SECUREBOOT_ENABLE probe. */
.syntax unified
.cpu cortex-a53
.arm
.section .text
.global _start
_start:
    ldr r6, =0x2fe00000
    ldr r5, =0x2fe00100
    ldr r0, =0x82005100
    mov r1, #0
    mov r2, #7
    ldr r3, =0x31000000
    mov r4, #0x200
    smc #0
    str r0, [r5]
    cmp r0, #0
    bne .Lend
    ldr r0, =0x82005102
    mov r1, #0
    mov r2, #0
    mov r3, #0
    smc #0
    str r0, [r5, #0x10]
.Lend:
    b .Lend
