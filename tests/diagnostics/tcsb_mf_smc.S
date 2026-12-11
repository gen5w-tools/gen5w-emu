/* Owned manufacturing-endpoint probe. Executed only by an explicit debugger test. */
.syntax unified
.cpu cortex-a53
.arm
.section .text
.global _start
_start:
    ldr r6, =0x2fe00000
    ldr r4, =0x2fe00100
    ldr r0, =0x82005102
    mov r1, #0
    mov r2, #0
    mov r3, #0
    smc #0
    stmia r4, {r0-r3}
.global tcsb_mf_key_write_end
tcsb_mf_key_write_end:
    nop
    str r0, [r4, #0x10]
    str r1, [r4, #0x14]
    str r2, [r4, #0x18]
    str r3, [r4, #0x1c]
.global tcsb_mf_end
tcsb_mf_end:
    b tcsb_mf_end
