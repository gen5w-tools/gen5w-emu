/* SPDX-License-Identifier: GPL-2.0-or-later
 * Explicit guest diagnostic only: release the vendor's display-update lock
 * through its documented userspace ioctl. Never run by the emulator itself.
 * tccfb_ioctrl.h TCC_FB_UPDATE_LOCK=0x0402; argument is an int pointer.
 */
.syntax unified
.arm
.text
.global _start
_start:
    adr r0, .Lpath
    mov r1, #2
    mov r2, #0
    mov r7, #5
    svc #0
    cmp r0, #0
    blt .Lerror
    movw r1, #0x0402
    adr r2, .Lunlock
    mov r7, #54
    svc #0
    cmp r0, #0
    blt .Lerror
    mov r0, #0
    b .Lexit
.Lerror:
    mov r0, #1
.Lexit:
    mov r7, #1
    svc #0
.align 2
.Lunlock: .word 0
.Lpath: .asciz "/dev/graphics/fb0"
