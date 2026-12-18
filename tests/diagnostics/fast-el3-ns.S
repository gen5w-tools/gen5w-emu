/* Owned nonsecure ARM and Thumb payload for downstream Fast Mode. */
.syntax unified
.fpu neon
.arm
.text
.macro payload_addr rd, label
    ldr \rd, 1f
    b 2f
1:  .word 0x20200000 + \label - .Lpayload_start
2:
.endm
.Lpayload_start:
    movw r0, #0
    movt r0, #0x2030
    mov r2, #14
    mov r3, #7
    add r4, r2, r3
    ldm r0, {r2, r3, r5, r6, r7}
    movw r0, #57412             // 8193 * 7 + 11 * 4 + (2 + 3) + (1 + 3) + 2 + 6
    cmp r2, r0
    bne .Lfail
    cmp r3, #0x60000000        // NZCV from the last SUBS
    bne .Lfail
    cmp r4, #21
    bne .Lfail
    movw r0, #0x1030
    cmp r5, r0
    bne .Lfail
    cmp r6, #0x88
    bne .Lfail
    cmp r7, #0
    bne .Lfail

    // Identity-map this section with LPAE, then exercise real EL0 -> EL1 SVC.
    movw r8, #0
    movt r8, #0x2038
    add r9, r8, #0x1000
    orr r10, r9, #3
    mov r11, #0
    strd r10, r11, [r8]           // L1 table descriptor
    mov r8, r9
    movw r10, #0x441
    movt r10, #0x2020
    movw r12, #0x808
    add r12, r12, r8
    strd r10, r11, [r12]         // L2 block, AF set and EL0 read/write
    sub r8, r8, #0x1000
    // TTBR1 maps the top 1 GiB. Use separate global and non-global blocks.
    add r4, r8, #0x2000
    movw r10, #0x401
    movt r10, #0x2020
    strd r10, r11, [r4]
    movw r10, #0xc01
    movt r10, #0x2060
    strd r10, r11, [r4, #8]
    movw r9, #0
    movt r9, #0x8002
    mcr p15, 0, r9, c2, c0, 2    // TTBCR.EAE
    mcrr p15, 0, r8, r11, c2     // TTBR0
    mcrr p15, 1, r4, r11, c2     // TTBR1
    mov r9, #0xff
    mcr p15, 0, r9, c10, c2, 0   // MAIR0, normal write-back
    payload_addr r9, .Lvectors
    mcr p15, 0, r9, c12, c0, 0    // VBAR
    mov r9, #2
    mcr p15, 0, r9, c14, c1, 0    // allow EL0 CNTVCT reads
    mrc p15, 0, r9, c1, c0, 0
    bic r9, r9, #0x2000          // use VBAR
    orr r9, r9, #1
    dsb
    mcr p15, 0, r9, c1, c0, 0
    isb
    // ARM loop with a virtual RAM read and flag-setting backedge.
    mov r0, #8192
    payload_addr r1, .Lhvf_data
    mov r2, #0
.Lhvf_arm_loop:
    ldmia r1, {r3, r12}
    add r2, r2, r3
    subs r0, r0, #1
    bne .Lhvf_arm_loop
    cmp r2, #0xe000
    bne .Lfail
    cmp r12, #9
    bne .Lfail
    dsb
    // A bounded region follows a local BL and BX LR without changing flags.
    mov r0, #4096
    mov r2, #0
.Lhvf_call_loop:
    .word 0xeb000000 | ((.Lhvf_local_leaf - . - 8) >> 2) // local BL, no relocation
    subs r0, r0, #1
    bne .Lhvf_call_loop
    cmp r2, #8192
    bne .Lfail
    b .Lhvf_call_done
.Lhvf_local_leaf:
    add r2, r2, #2
    bx lr
.Lhvf_call_done:
    // The hot loop reads RAM, then faults on its final iteration. The abort
    // must be delivered once by TCG at the original guest instruction.
    mov r0, #4096
    payload_addr r1, .Lhvf_data
    mov r2, #0
    mov r5, #0x50000000
    mov r6, #0
    mov r7, #0x5a
    movw r12, #0x4000
    movt r12, #0x2020
    str r2, [r12]
.Lhvf_fault_loop:
    ldr r3, [r12]
    add r3, r3, #1
    str r3, [r12]
    cmp r0, #1
    moveq r1, r5
.Lhvf_fault_load:
    ldr r3, [r1]
    add r2, r2, r3
    subs r0, r0, #1
    bne .Lhvf_fault_loop
    cmp r2, #0x7000
    bne .Lfail
    cmp r6, #1
    bne .Lfail
    ldr r3, [r12]
    cmp r3, #4096
    bne .Lfail
    mov r7, #0
    // LDM and STM share a slice and use the same writable mirror.
    mov r0, #4096
    add r1, r12, #32
    add r6, r12, #64
    mov r2, #1
    mov r3, #2
    mov r5, #3
    stmia r6, {r3, r5}
.Lhvf_stm_loop:
    ldmia r6, {r3, r5}
    stmia r1, {r2, r3, r5}
    add r2, r2, #1
    subs r0, r0, #1
    bne .Lhvf_stm_loop
    ldr r2, [r1]
    cmp r2, #4096
    bne .Lfail
    ldr r3, [r1, #4]
    cmp r3, #2
    bne .Lfail
    ldr r5, [r1, #8]
    cmp r5, #3
    bne .Lfail
    // A writable slice can fill its root. The next slice must map new
    // pages and keep the stores that retired before the fall back to TCG.
    movw r5, #0
    movt r5, #0x2024
    add r3, r5, #0x100000
    mov r1, r5
    mov r2, #0
.Lpressure_init:
    str r2, [r1]
    add r1, r1, #4096
    dmb
    cmp r1, r3
    bne .Lpressure_init
    mov r1, r5
    mov r0, #8192
.Lpressure_loop:
    ldr r2, [r1]
    add r2, r2, #1
    str r2, [r1]
    add r1, r1, #4096
    cmp r1, r3
    moveq r1, r5
    subs r0, r0, #1
    bne .Lpressure_loop
    mov r1, r5
.Lpressure_check:
    ldr r2, [r1]
    add r1, r1, #4096
    cmp r2, #32
    bne .Lfail
    cmp r1, r3
    bne .Lpressure_check
    // TTBR1's global block survives a TTBR0 ASID change. Its non-global
    // block must be walked for the new ASID even though the root matches.
    movw r0, #0x1800
    movt r0, #0xc000
    mov r1, #0x51
    str r1, [r0]
    mov r2, #0
    movt r2, #0xc020
    mov r3, #0x62
    str r3, [r2]
    mov r12, #4096
    mov r7, #0
    .globl hvf_before_asid
hvf_before_asid:
.Lhvf_before_asid:
    ldr r6, [r2]
    add r7, r7, r6
    subs r12, r12, #1
    bne .Lhvf_before_asid
    cmp r7, #0x62000
    bne .Lfail
    movt r10, #0x2080
    strd r10, r11, [r4, #8]
    mov r5, #0x10000
    dsb
    mcrr p15, 0, r8, r5, c2
    isb
    ldr r6, [r0]
    cmp r6, r1
    bne .Lfail
    mov r12, #4096
    mov r7, #0
    .globl hvf_after_asid
hvf_after_asid:
.Lhvf_after_asid:
    ldr r6, [r2]
    add r7, r7, r6
    subs r12, r12, #1
    bne .Lhvf_after_asid
    cmp r7, #0
    bne .Lfail
    // A guest TLBI must still invalidate an existing global entry.
    movw r10, #0x401
    movt r10, #0x2080
    strd r10, r11, [r4]
    dsb
    mcr p15, 0, r0, c8, c7, 1
    dsb
    isb
    ldr r6, [r0]
    cmp r6, #0
    bne .Lfail
    // Re-enter a translated function after changing its first instruction.
    payload_addr r0, .Lgenerated
    blx r0
    cmp r6, #1
    bne .Lfail
    movw r1, #0x6002
    movt r1, #0xe3a0          // mov r6, #2
    str r1, [r0]
    mcr p15, 0, r0, c7, c11, 1
    dsb
    mcr p15, 0, r0, c7, c5, 1
    dsb
    isb
    blx r0
    cmp r6, #2
    bne .Lfail
    // Enable VFP/NEON before branching into a separate translated block.
    mov r0, #0xf00000
    mcr p15, 0, r0, c1, c0, 2
    isb
    mov r0, #0x40000000
    vmsr fpexc, r0
    payload_addr r0, .Lvectors_enabled
    blx r0
    // One naturally aligned RAM transfer and one across a TLB boundary.
    movw r0, #0x1000
    movt r0, #0x2020
    mov r1, #1
    mov r2, #2
    mov r3, #3
    mov r4, #4
    mov r5, #5
    mov r6, #6
    stmia r0, {r1-r6}
    mov r6, #0
    ldmia r0!, {r1-r6}
    movw r12, #0x1018
    movt r12, #0x2020
    cmp r0, r12
    bne .Lfail
    cmp r6, #6
    bne .Lfail
    sub r0, r0, #0x24
    stmia r0, {r1-r6}
    mov r6, #0
    ldmia r0, {r1-r6}
    cmp r6, #6
    bne .Lfail
    movw r0, #0x1100
    movt r0, #0x2020
    payload_addr r6, .Lloaded_pc
    stmia r0, {r1-r6}
    ldmia r0!, {r1-r5, pc}
    b .Lfail
.Lloaded_pc:
    movw r12, #0x1118
    movt r12, #0x2020
    cmp r0, r12
    bne .Lfail
    mov r9, #0xf0                // Thumb user mode, IRQ and FIQ masked
    payload_addr r5, .Lhvf_data
    msr spsr_cxsf, r9
    payload_addr lr, .Luser
    movs pc, lr
.thumb
.Luser:
    movw r0, #8192
    movs r2, #0
.Lhvf_thumb_loop:
    ldr r3, [r5]
    adds r2, r2, r3
    subs r0, r0, #1
    bne.w .Lhvf_thumb_loop
    movw r0, #0xe000
    cmp r2, r0
    bne .Lbad_user
    adr.w r6, .Lthumb_wide_leaf
    orr.w r6, r6, #1
    movw r7, #1536
.Lcall_wide:
    movs r0, #3
    blx r6
    cmp r0, #129
    bne .Lbad_user
    subs r7, r7, #1
    bne .Lcall_wide
    movw r1, #0x4000
    movt r1, #0x2020
    add.w r2, r1, #128
    movw r0, #4096
    .globl hvf_thumb_neon_copy
hvf_thumb_neon_copy:
.Lhvf_thumb_neon_copy:
    vld1.8 {d4-d5}, [r1]
    vst1.8 {d4-d5}, [r2]
    subs r0, r0, #1
    bne.w .Lhvf_thumb_neon_copy
    vld1.8 {d6-d7}, [r2]
    vmov.32 r0, d7[1]
    movw r3, #16393
    cmp r0, r3
    bne .Lbad_user
    movs r7, #0
    cbnz r7, .Lbad_user
    cbz r7, .Lbranch_taken
    b .Lbad_user
.Lbranch_taken:
    mrrc p15, 1, r8, r9, c14
    svc #42
    mrrc p15, 1, r10, r11, c14
    cmp r11, r9
    blo .Lbad_user
    bhi .Lclock_ok
    cmp r10, r8
    blo .Lbad_user
.Lclock_ok:
    cmp r4, #0x5a
    bne .Lbad_user
    movs r7, #1
    b .Lsvc_exit
.Lbad_user:
    movs r7, #2
.Lsvc_exit:
    svc #1
    b .

.balign 128
.Lthumb_wide_leaf:
    ldr.w r1, .Lthumb_data_ref
    movs r2, #4
    ldr r3, [r1, r2]
    movs r5, #9
    cmp r3, r5
    bne .Lbad_user
    ldr.w r1, .Lthumb_data_ref
    movs r2, #4
    ldr r1, [r1, r2]
    cmp r1, r5
    bne .Lbad_user
    ldr.w r1, .Lthumb_data_ref
    movs r2, #4
    ldr r2, [r1, r2]
    cmp r2, r5
    bne .Lbad_user
    movs r3, #0
    .balign 4
    nop
    add r3, pc
    nop
.Lthumb_pc_early:
    adr r5, .Lthumb_pc_early
    cmp r3, r5
    bne .Lbad_user
    add.w r0, r0, #10
    sub.w r0, r0, #4
    and.w r0, r0, #0xff
    orr.w r0, r0, #0x100
    eor.w r0, r0, #0x100
    bic.w r0, r0, #8
    mov.w r1, #0x00ff00ff
    and.w r1, r1, #0xff
    add.w r0, r0, r1, lsl #1
    sub.w r0, r0, r1, lsr #1
    rsb.w r0, r0, #512
    orr.w r0, r0, r1, ror #8
    eor.w r0, r0, #0xff000000
    cmp.w r0, #128
    ands.w r0, r0, r1, lsl #1
    mov.w r1, #1
    adc.w r0, r0, r1

    // Exercise the wider Thumb integer frontend without changing the return value.
    mov r12, r7
    movs r7, #11
    movs r2, #3
    lsls r3, r2, #3
    lsrs r3, r3, #2
    asrs r3, r3, #1
    cmp r3, #3
    bne .Lbad_user
    lsrs r3, r3, #32
    cmp r3, #0
    bne .Lbad_user
    movs r7, #12
    movs r2, #3
    mla r3, r2, r3, r2
    cmp r3, #3
    bne .Lbad_user
    movs r3, #12
    mla r3, r2, r3, r2
    cmp r3, #39
    bne .Lbad_user
    movs r7, #13
    ubfx r8, r3, #2, #4
    cmp r8, #9
    bne .Lbad_user
    clz r9, r8
    cmp r9, #28
    bne .Lbad_user
    lsl.w r10, r8, r2
    cmp r10, #72
    bne .Lbad_user
    lsr.w r11, r10, r2
    cmp r11, #9
    bne .Lbad_user
    movs r7, #14
    movs r2, #33
    lsl.w r10, r8, r2
    cmp r10, #0
    bne .Lbad_user
    movs r2, #3
    ror.w r10, r8, r2
    lsr.w r11, r8, r2
    cmp r11, #1
    bne .Lbad_user
    movs r7, #15
    uxtb r5, r3
    uxth r5, r5
    cmp r5, #39
    bne .Lbad_user
    mov.w r3, #-1
    sxtb r5, r3
    cmp r5, r3
    bne .Lbad_user
    movs r7, #16
    movs r3, #0
    .balign 4
    nop
    add r3, pc
    nop
.Lthumb_pc_expected:
    adr r5, .Lthumb_pc_expected
    cmp r3, r5
    bne .Lbad_user
    movs r7, #17
    ldr.w r1, .Lthumb_data_ref
    movs r2, #4
    str r3, [r1, r2]
    ldr r5, [r1, r2]
    cmp r5, r3
    bne .Lbad_user
    str.w r8, [r1, r2, lsl #1]
    ldr.w r10, [r1, r2, lsl #1]
    cmp r10, r8
    bne .Lbad_user
    movs r3, #9
    str r3, [r1, #4]
    mov r7, r12
    bx lr
    .balign 4
.Lthumb_data_ref:
    .word 0x20200000 + .Lhvf_data - .Lpayload_start

.arm
.balign 32
.Lvectors:
    b .Lfail
    b .Lfail
    b .Lsvc
    b .Lfail
    b .Ldata_abort
    b .Lfail
    b .Lfail
    b .Lfail
.Ldata_abort:
    cmp r7, #0x5a
    bne .Lfail
    payload_addr r3, .Lhvf_fault_load
    add r3, r3, #8
    cmp lr, r3
    bne .Lfail
    add r6, r6, #1
    mov r3, #7
    subs pc, lr, #4
.Lsvc:
    cmp r7, #0
    moveq r4, #0x5a
    movseq pc, lr
    cmp r7, #1
    bne .Lfail
    payload_addr r1, .Lpass
    b .Lexit
.Lfail:
    payload_addr r1, .Lbad
.Lexit:
    mov r0, #0x20               // semihosting SYS_EXIT_EXTENDED
    svc #0x123456
    b .
.balign 4
.Lpass: .word 0x20026, 0
.Lbad:  .word 0x20026, 1
.Lhvf_data: .word 7, 9
.Lgenerated:
    mov r6, #1
    bx lr
.Lvectors_enabled:
    vmov.f32 s0, #1.5
    vmov.f32 s1, #2.5
    vadd.f32 s2, s0, s1
    vmov r0, s2
    movw r1, #0
    movt r1, #0x4080           // 4.0f
    cmp r0, r1
    bne .Lfail
    vmov.i32 q0, #4
    vmov.i32 q1, #5
    vadd.i32 q2, q0, q1
    mov r0, #4096
.Lhvf_neon_loop:
    vadd.i32 q2, q2, q0
    subs r0, r0, #1
    bne .Lhvf_neon_loop
    vmov.32 r0, d5[1]
    movw r1, #16393
    cmp r0, r1
    bne .Lfail
    movw r1, #0x4000
    movt r1, #0x2020
    add r2, r1, #64
    vst1.8 {d4-d5}, [r1]
    vmov.i32 q3, #0
    mov r0, #4096
    .globl hvf_neon_copy
hvf_neon_copy:
.Lhvf_neon_copy:
    vld1.8 {d4-d5}, [r1]
    vst1.8 {d4-d5}, [r2]
    subs r0, r0, #1
    bne .Lhvf_neon_copy
    vld1.8 {d6-d7}, [r2]
    vmov.32 r0, d7[1]
    movw r1, #16393
    cmp r0, r1
    bne .Lfail
    bx lr
