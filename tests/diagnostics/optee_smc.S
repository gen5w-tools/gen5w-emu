/* Owned REE OP-TEE identity probe. Executed only by an explicit debugger test. */
.syntax unified
.cpu cortex-a53
.arm
.section .text
.global _start
_start:
    ldr r4, =0xf0039000
    ldr r0, =0xbf00ff01
    mov r1, #0
    mov r2, #0
    mov r3, #0
    smc #0
    stmia r4, {r0-r3}
.global optee_smc_uid_end
optee_smc_uid_end:
    nop
    ldr r0, =0xb2000001
    smc #0
    str r0, [r4, #0x10]
    str r1, [r4, #0x14]
    str r2, [r4, #0x18]
    str r3, [r4, #0x1c]
.global optee_smc_end
optee_smc_end:
    b optee_smc_end
