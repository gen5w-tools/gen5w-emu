/* Owned A32 diagnostic: RAM, Thumb, PL011 divisor/config/FIFO/loopback, GIC timer IRQ. */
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
    movw r0, #0
    movt r0, #0x2020
    mcr p15, 0, r0, c12, c0, 0
    isb
    cps #0x12
    mov sp, #0x20400000
    cps #0x13
    movw sp, #0
    movt sp, #0x2050
    mov r4, #0x21000000
    mov r0, #0x5a
    str r0, [r4]
    ldr r1, [r4]
    cmp r0, r1
    bne fail
    adr r0, thumb_check
    orr r0, r0, #1
    blx r0
    cmp r0, #42
    bne fail
    movw r5, #0
    movt r5, #0x1660
    // PL011 has separate baud divisors, no 8250 DLAB or scratch register.
    mov r0, #13
    str r0, [r5, #0x24]    // IBRD
    ldr r1, [r5, #0x24]
    cmp r0, r1
    bne fail
    mov r0, #3
    str r0, [r5, #0x28]    // FBRD
    ldr r1, [r5, #0x28]
    cmp r0, r1
    bne fail
    mov r0, #0x70         // LCR_H: 8-bit words, FIFO enabled
    str r0, [r5, #0x2c]
    ldr r1, [r5, #0x2c]
    cmp r0, r1
    bne fail
    ldr r1, [r5, #0x18]   // FR.RXFE after FIFO reset
    tst r1, #0x10
    beq fail
    movw r0, #0x381       // CR: UARTEN, TXE, RXE, LBE
    str r0, [r5, #0x30]
    ldr r1, [r5, #0x30]
    cmp r0, r1
    bne fail
    mov r3, #0x10000
loopback_tx_ready:
    ldr r1, [r5, #0x18]
    tst r1, #0x20         // FR.TXFF
    beq loopback_send
    subs r3, r3, #1
    bne loopback_tx_ready
    b fail
loopback_send:
    mov r0, #0x55
    str r0, [r5]         // QEMU also emits this 'U' to the host backend
    mov r3, #0x10000
loopback_rx_ready:
    ldr r1, [r5, #0x18]
    tst r1, #0x10         // FR.RXFE
    beq loopback_receive
    subs r3, r3, #1
    bne loopback_rx_ready
    b fail
loopback_receive:
    ldr r1, [r5]
    cmp r0, r1
    bne fail
    ldr r1, [r5, #0x18]
    tst r1, #0x10         // consuming the byte empties RX FIFO
    beq fail
    movw r0, #0x301       // disable loopback, retain UART/RX/TX enable
    str r0, [r5, #0x30]
    mov r0, #0
    str r0, [r4]
    movw r6, #0
    movt r6, #0x1730
    add r6, r6, #0x1000
    mov r0, #1
    str r0, [r6]
    mov r0, #0x40000000
    str r0, [r6, #0x100]    // physical timer PPI 30
    add r6, r6, #0x1000
    mov r0, #255
    str r0, [r6, #4]
    mov r0, #1
    str r0, [r6]
    mov r0, #100
    mcr p15, 0, r0, c14, c2, 0
    mov r0, #1
    mcr p15, 0, r0, c14, c2, 1
    cpsie i
wait:
    cpsid i
    ldr r0, [r4]
    cmp r0, #100
    bhs passed
    // WFI wakes for a pending physical IRQ even while CPSR.I is set.
    // Masking around the condition avoids sleeping after the final IRQ.
    wfi
    cpsie i
    b wait
passed:
    cpsid i
    adr r2, message
print:
    ldrb r1, [r2], #1
    cmp r1, #0
    beq done
    mov r3, #0x10000
print_tx_ready:
    ldr r0, [r5, #0x18]
    tst r0, #0x20
    beq print_byte
    subs r3, r3, #1
    bne print_tx_ready
    b fail
print_byte:
    strb r1, [r5]
    b print
done:
    mov r0, #0x20
    adr r1, good
    svc #0x123456
park: b park
irq:
    push {r0-r3,r12,lr}
    ldr r1, [r6, #12]
    cmp r1, #30
    bne fail
    ldr r3, [r4]
    add r3, r3, #1
    str r3, [r4]
    mov r2, #100
    mcr p15, 0, r2, c14, c2, 0
    cmp r3, #100
    movhs r2, #0
    mcrhs p15, 0, r2, c14, c2, 1
    str r1, [r6, #16]
    dsb sy
    pop {r0-r3,r12,lr}
    subs pc, lr, #4
fail:
    mov r0, #0x20
    adr r1, bad
    svc #0x123456
    b park
.align 2
good: .word 0x20026, 0
bad: .word 0x20026, 1
message: .asciz "GEN5W CORE PASS\n"
.align 2
.thumb
.thumb_func
thumb_check:
    movs r0, #42
    bx lr
