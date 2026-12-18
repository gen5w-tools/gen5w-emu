/* Owned EL3 benchmark with a hot branch, call, return and loop. */
.text
    movz w0, #0x2d00
    movk w0, #0x131, lsl #16   // 20,000,000 iterations
    mov w1, #0
    mov w2, #0
.Lloop:
    add w1, w1, #1
    tbz w1, #0, .Leven
    bl .Ladd_two
    b .Lnext
.Leven:
    add w2, w2, #1
.Lnext:
    subs w0, w0, #1
    b.ne .Lloop

    movz w4, #0xc380
    movk w4, #0x1c9, lsl #16   // expected count = iterations * 3 / 2
    cmp w2, w4
    adr x1, .Lpass
    adr x2, .Lfail
    csel x1, x1, x2, eq
    mov x0, #0x20
    hlt #0xf000
.Ladd_two:
    add w2, w2, #2
    ret
.balign 8
.Lpass: .quad 0x20026, 0
.Lfail: .quad 0x20026, 1
