.syntax unified
.cpu cortex-a53
.arm
.text
.global _start
_start:
    mov r4,#0x41000000
    mov r0,#42
    str r0,[r4]
    movw r4,#0
    movt r4,#0x4110
    mov r0,#43
    str r0,[r4]
    movw r4,#0
    movt r4,#0x4140
    mov r1,#0
    mov r2,#0
.Ltable:
    orr r0,r2,#0xc00
    orr r0,r0,#2
    str r0,[r4,r1,lsl #2]
    add r2,r2,#0x100000
    add r1,r1,#1
    cmp r1,#4096
    bne .Ltable
    mov r0,#0
    mcr p15,0,r0,c2,c0,2
    mcr p15,0,r4,c2,c0,0
    mov r0,#3
    mcr p15,0,r0,c3,c0,0
    mrc p15,0,r8,c1,c0,0
    orr r8,r8,#1
    mov r7,#10000
    mov r6,#0
    mov r5,#0x50000000
.Lloop:
    mov r0,#0x41000000
    add r0,r0,r6,lsl #20
    orr r0,r0,#0xc00
    orr r0,r0,#2
    mov r1,#0x1400
    str r0,[r4,r1]
    dsb sy
    mov r0,#0
    mcr p15,0,r0,c8,c7,0
    mcr p15,0,r8,c1,c0,0
    isb
    ldr r2,[r5]
    add r3,r6,#42
    cmp r2,r3
    bne .Lfail
    bic r0,r8,#1
    mcr p15,0,r0,c1,c0,0
    isb
    eor r6,r6,#1
    subs r7,r7,#1
    bne .Lloop
    mov r0,#0x09000000
    mov r1,#80
    str r1,[r0]
    mov r0,#0x20
    adr r1,.Lexit
    svc #0x123456
.Lpark:b .Lpark
.Lfail:
    mov r0,#0x20
    adr r1,.Lbad
    svc #0x123456
    b .Lpark
.Lexit:.word 0x20026,0
.Lbad:.word 0x20026,1
