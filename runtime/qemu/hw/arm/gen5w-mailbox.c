/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Two real mailbox terminals, TCC805x Part11 ch18. No synthetic peer ACKs. */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "hw/irq.h"
#include "migration/vmstate.h"
#define TYPE_GEN5W_MAILBOX "gen5w-mailbox-pair"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WMailbox, GEN5W_MAILBOX)
typedef struct MailboxEnd {
    Gen5WMailbox *owner;
    unsigned index;
    MemoryRegion regs;
    uint32_t control, terminal, command[8], data[128];
    uint32_t command_head, command_count, data_head, data_count;
    bool tx_done;
} MailboxEnd;
struct Gen5WMailbox {
    SysBusDevice parent_obj;
    MailboxEnd end[2];
    qemu_irq irq[4]; /* RX, TX-done for each endpoint. */
};
static unsigned visible_commands(MailboxEnd *e)
{
    return qatomic_read(&e->control) & (1u << 5) ?
           qatomic_read(&e->command_count) : 0;
}
static void mailbox_update(Gen5WMailbox *s)
{
    const unsigned thresholds[] = {1, 2, 4, 8};
    for (unsigned i = 0; i < 2; i++) {
        MailboxEnd *e = &s->end[i], *peer = &s->end[i ^ 1];
        uint32_t control = qatomic_read(&e->control);
        qemu_set_irq(s->irq[i * 2], (control & (1u << 4)) &&
                     visible_commands(peer) >= thresholds[control & 3]);
        qemu_set_irq(s->irq[i * 2 + 1], (control & (1u << 20)) && e->tx_done);
    }
}
static uint32_t data_status(unsigned count)
{
    return count | (!count ? 1u << 31 : 0) | (count == 128 ? 1u << 30 : 0);
}

/* CM4 firmware polls these status words continuously while Android runs.
 * Only immutable snapshots are lock-free; consuming queue entries stays in
 * mailbox_read under the BQL. All fields observed here use atomic accesses. */
static bool mailbox_try_read_u32(void *opaque, hwaddr off, uint32_t *value)
{
    MailboxEnd *e = opaque, *peer = &e->owner->end[e->index ^ 1];

    switch (off) {
    case 0x40:
        *value = qatomic_read(&e->control);
        return true;
    case 0x44: {
        unsigned tx = qatomic_read(&e->command_count);
        unsigned rx = visible_commands(peer);
        *value = (rx << 20) | (rx == 8 ? 1u << 17 : 0) | (!rx ? 1u << 16 : 0) |
                 (tx << 4) | (tx == 8 ? 2 : 0) | (!tx ? 1 : 0);
        return true;
    }
    case 0x50:
        *value = data_status(qatomic_read(&e->data_count));
        return true;
    case 0x54:
        *value = data_status(qatomic_read(&peer->data_count));
        return true;
    case 0x7c:
        *value = (qatomic_read(&e->terminal) & 1) |
                 ((qatomic_read(&peer->terminal) & 1) << 16);
        return true;
    default:
        return false;
    }
}

static MemTxResult mailbox_read(void *opaque, hwaddr off, uint64_t *value,
                                unsigned size, MemTxAttrs attrs)
{
    MailboxEnd *e = opaque, *peer = &e->owner->end[e->index ^ 1];
    if (off >= 0x20 && off <= 0x3c) {
        if (!visible_commands(peer)) { return MEMTX_ERROR; }
        *value = peer->command[peer->command_head];
        peer->command_head = (peer->command_head + 1) % 8;
        qatomic_set(&peer->command_count, qatomic_read(&peer->command_count) - 1);
        if (!qatomic_read(&peer->command_count)) { peer->tx_done = true; }
        mailbox_update(e->owner);
        return MEMTX_OK;
    }
    switch (off) {
    case 0x40: *value = qatomic_read(&e->control); return MEMTX_OK;
    case 0x44: {
        unsigned tx = qatomic_read(&e->command_count), rx = visible_commands(peer);
        *value = (rx << 20) | (rx == 8 ? 1u << 17 : 0) | (!rx ? 1u << 16 : 0) |
                 (tx << 4) | (tx == 8 ? 2 : 0) | (!tx ? 1 : 0);
        return MEMTX_OK;
    }
    case 0x50: *value = data_status(qatomic_read(&e->data_count)); return MEMTX_OK;
    case 0x54: *value = data_status(qatomic_read(&peer->data_count)); return MEMTX_OK;
    case 0x70:
        if (!qatomic_read(&peer->data_count)) { return MEMTX_ERROR; }
        *value = peer->data[peer->data_head];
        peer->data_head = (peer->data_head + 1) % 128;
        qatomic_set(&peer->data_count, qatomic_read(&peer->data_count) - 1);
        return MEMTX_OK;
    case 0x7c:
        *value = (qatomic_read(&e->terminal) & 1) |
                 ((qatomic_read(&peer->terminal) & 1) << 16);
        return MEMTX_OK;
    default: return MEMTX_DECODE_ERROR;
    }
}
static void mailbox_control(MailboxEnd *e, uint32_t value)
{
    if (value & (1u << 6)) {
        e->command_head = 0;
        qatomic_set(&e->command_count, 0);
    }
    if (value & (1u << 7)) {
        e->data_head = 0;
        qatomic_set(&e->data_count, 0);
    }
    if (value & (1u << 21)) { e->tx_done = false; }
    qatomic_set(&e->control, value & ~((1u << 6) | (1u << 7) | (1u << 21)));
    mailbox_update(e->owner);
}
static MemTxResult mailbox_write(void *opaque, hwaddr off, uint64_t value,
                                 unsigned size, MemTxAttrs attrs)
{
    MailboxEnd *e = opaque;
    if (off <= 0x1c) {
        unsigned count = qatomic_read(&e->command_count);
        if (count == 8) { return MEMTX_ERROR; }
        e->command[(e->command_head + count) % 8] = value;
        smp_wmb();
        qatomic_set(&e->command_count, count + 1);
        e->tx_done = false;
        mailbox_update(e->owner);
        return MEMTX_OK;
    }
    switch (off) {
    case 0x40: mailbox_control(e, value); return MEMTX_OK;
    case 0x60: {
        unsigned count = qatomic_read(&e->data_count);
        if (count == 128) { return MEMTX_ERROR; }
        e->data[(e->data_head + count) % 128] = value;
        smp_wmb();
        qatomic_set(&e->data_count, count + 1);
        return MEMTX_OK;
    }
    case 0x74: mailbox_control(e, qatomic_read(&e->control) | value); return MEMTX_OK;
    case 0x78: mailbox_control(e, qatomic_read(&e->control) & ~value); return MEMTX_OK;
    case 0x7c: qatomic_set(&e->terminal, value & 1); return MEMTX_OK;
    default: return MEMTX_DECODE_ERROR;
    }
}
static const MemoryRegionOps mailbox_ops = {
    .read_with_attrs = mailbox_read, .write_with_attrs = mailbox_write,
    .try_read_u32 = mailbox_try_read_u32,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static void mailbox_reset(DeviceState *dev)
{
    Gen5WMailbox *s = GEN5W_MAILBOX(dev);
    for (unsigned i = 0; i < 2; i++) {
        MailboxEnd *e = &s->end[i];
        e->control = e->terminal = 0;
        e->command_head = e->command_count = e->data_head = e->data_count = 0;
        e->tx_done = false;
        memset(e->command, 0, sizeof(e->command));
        memset(e->data, 0, sizeof(e->data));
    }
    mailbox_update(s);
}
static int mailbox_post_load(void *opaque, int version)
{
    Gen5WMailbox *s = opaque;
    for (unsigned i = 0; i < 2; i++) {
        MailboxEnd *e = &s->end[i];
        if (e->command_head >= 8 || e->command_count > 8 ||
            e->data_head >= 128 || e->data_count > 128) { return -EINVAL; }
    }
    mailbox_update(s);
    return 0;
}
static const VMStateDescription end_vmstate = {
    .name = "gen5w-mailbox-end", .version_id = 1, .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32(control, MailboxEnd), VMSTATE_UINT32(terminal, MailboxEnd),
        VMSTATE_UINT32_ARRAY(command, MailboxEnd, 8), VMSTATE_UINT32_ARRAY(data, MailboxEnd, 128),
        VMSTATE_UINT32(command_head, MailboxEnd), VMSTATE_UINT32(command_count, MailboxEnd),
        VMSTATE_UINT32(data_head, MailboxEnd), VMSTATE_UINT32(data_count, MailboxEnd),
        VMSTATE_BOOL(tx_done, MailboxEnd), VMSTATE_END_OF_LIST()
    },
};
static const VMStateDescription mailbox_vmstate = {
    .name = TYPE_GEN5W_MAILBOX, .version_id = 1, .minimum_version_id = 1,
    .post_load = mailbox_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_STRUCT_ARRAY(end, Gen5WMailbox, 2, 1, end_vmstate, MailboxEnd),
        VMSTATE_END_OF_LIST()
    },
};
static void mailbox_init(Object *obj)
{
    Gen5WMailbox *s = GEN5W_MAILBOX(obj);
    for (unsigned i = 0; i < 2; i++) {
        s->end[i].owner = s;
        s->end[i].index = i;
        memory_region_init_io(&s->end[i].regs, obj, &mailbox_ops, &s->end[i],
                              i ? "gen5w.mailbox.ap" : "gen5w.mailbox.r5", 0x80);
        sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->end[i].regs);
        sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq[i * 2]);
        sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq[i * 2 + 1]);
    }
}
static void mailbox_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    device_class_set_legacy_reset(dc, mailbox_reset);
    dc->vmsd = &mailbox_vmstate;
}
static const TypeInfo mailbox_type = {
    .name = TYPE_GEN5W_MAILBOX, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WMailbox), .instance_init = mailbox_init,
    .class_init = mailbox_class_init,
};
static void mailbox_register(void) { type_register_static(&mailbox_type); }
type_init(mailbox_register)
