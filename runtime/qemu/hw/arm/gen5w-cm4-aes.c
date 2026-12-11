/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Experimental CM4 local AES register interface, inferred from stock firmware
 * routines 42cc/4794/48c4/493c/4b9c/4bc0. AES-256 ECB channels; physical
 * key-source/extra input-bank semantics still require independent validation.
 * Results are computed, never replaced with authentication-success values.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "hw/irq.h"
#include "crypto/aes.h"
#include "qemu/bswap.h"
#include "migration/vmstate.h"
#define TYPE_CM4_AES "gen5w-cm4-aes"
OBJECT_DECLARE_SIMPLE_TYPE(CM4AES, CM4_AES)
struct CM4AES { SysBusDevice parent_obj; MemoryRegion regs, key_regs; uint32_t key_words[0x120 / 4]; uint32_t words[0x280 / 4]; qemu_irq irq; };
static void aes_irq(CM4AES *s)
{
    uint32_t pending = s->words[8 / 4];
    uint32_t enabled = s->words[0x50 / 4];
    qemu_set_irq(s->irq, !!(pending & ((enabled << 16) | (enabled >> 16)) & 0x00ff00ff));
}
static bool aes_run(CM4AES *s, bool decrypt, uint32_t control)
{
    uint8_t key[32], input[16], output[16];
    unsigned channel = (control >> 4) & 7;
    /* The firmware supplies two 128-bit key groups. This experimental
     * profile treats them as one software-programmed AES-256 key. */
    for (unsigned group = 0; group < 2; group++) {
        for (unsigned i = 0; i < 4; i++) {
            stl_be_p(key + group * 16 + i * 4, s->words[(0x10 + group * 16) / 4 + 3 - i]);
        }
    }
    for (unsigned i = 0; i < 4; i++) {
        stl_be_p(input + i * 4, s->words[(0x110 + channel * 16) / 4 + 3 - i]);
    }
    AES_KEY schedule;
    if (decrypt) { AES_set_decrypt_key(key, 256, &schedule); AES_decrypt(input, output, &schedule); }
    else { AES_set_encrypt_key(key, 256, &schedule); AES_encrypt(input, output, &schedule); }
    for (unsigned i = 0; i < 4; i++) {
        s->words[(0x200 + channel * 16) / 4 + 3 - i] = ldl_be_p(output + i * 4);
    }
    s->words[8 / 4] |= 1U << (channel + (decrypt ? 16 : 0));
    aes_irq(s);
    return true;
}
static bool aes_valid(hwaddr off)
{
    return off <= 0x2c || (off >= 0x50 && off <= 0x8c) ||
           (off >= 0x110 && off <= 0x19c) || (off >= 0x200 && off <= 0x27c);
}
static MemTxResult aes_read(void *opaque, hwaddr off, uint64_t *value, unsigned size, MemTxAttrs attrs)
{
    CM4AES *s = opaque;
    if (!aes_valid(off)) { return MEMTX_DECODE_ERROR; }
    *value = s->words[off / 4];
    return MEMTX_OK;
}
static MemTxResult aes_write(void *opaque, hwaddr off, uint64_t value, unsigned size, MemTxAttrs attrs)
{
    CM4AES *s = opaque;
    if (!aes_valid(off)) { return MEMTX_DECODE_ERROR; }
    if (off >= 0x200) { return MEMTX_OK; }
    if (off == 8) { s->words[2] &= ~value; aes_irq(s); return MEMTX_OK; }
    s->words[off / 4] = value;
    if ((off == 0 || off == 4) && (value & 1)) {
        if (!aes_run(s, off == 4, value)) { return MEMTX_ERROR; }
        s->words[off / 4] &= ~1U;
    }
    if (off == 0x50) { aes_irq(s); }
    return MEMTX_OK;
}
/* CM4 crypto DMA front end, observed key-load operation. Completion is
 * contingent on successfully expanding the supplied AES key; data DMA remains
 * unsupported until its addressing and operation fields are established. */
static MemTxResult key_read(void *opaque, hwaddr off, uint64_t *value, unsigned size, MemTxAttrs attrs)
{
    CM4AES *s = opaque;
    *value = s->key_words[off / 4];
    return MEMTX_OK;
}
static MemTxResult key_write(void *opaque, hwaddr off, uint64_t value, unsigned size, MemTxAttrs attrs)
{
    CM4AES *s = opaque;
    if (off == 0 && (value & 0x80000000)) { return MEMTX_ERROR; }
    s->key_words[off / 4] = value;
    if (off == 0 && (value & 1)) {
        unsigned bytes = (((value >> 20) & 3) + 1) * 8;
        uint8_t key[32];
        AES_KEY schedule;
        if (bytes != 16 && bytes != 24 && bytes != 32) { return MEMTX_ERROR; }
        for (unsigned i = 0; i < bytes / 4; i++) {
            stl_be_p(key + i * 4, s->key_words[0x100 / 4 + bytes / 4 - 1 - i]);
        }
        int result = value & 2 ? AES_set_decrypt_key(key, bytes * 8, &schedule) :
                                AES_set_encrypt_key(key, bytes * 8, &schedule);
        if (result) { return MEMTX_ERROR; }
        s->key_words[8 / 4] |= value & 2 ? 1 : 2;
        s->key_words[0] &= ~1U;
    }
    return MEMTX_OK;
}
static const MemoryRegionOps key_ops = {
    .read_with_attrs = key_read, .write_with_attrs = key_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static const MemoryRegionOps aes_ops = {
    .read_with_attrs = aes_read, .write_with_attrs = aes_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static void aes_reset(DeviceState *dev) { CM4AES *s = CM4_AES(dev); memset(s->key_words, 0, sizeof(s->key_words)); memset(s->words, 0, sizeof(s->words)); aes_irq(s); }
static const VMStateDescription aes_vmstate = {
    .name = TYPE_CM4_AES, .version_id = 1, .minimum_version_id = 1,
    .fields = (const VMStateField[]) { VMSTATE_UINT32_ARRAY(key_words, CM4AES, 0x120 / 4), VMSTATE_UINT32_ARRAY(words, CM4AES, 0x280 / 4), VMSTATE_END_OF_LIST() },
};
static void aes_init(Object *obj) {
    CM4AES *s = CM4_AES(obj);
    memory_region_init_io(&s->regs, obj, &aes_ops, s, TYPE_CM4_AES, 0x280);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
    memory_region_init_io(&s->key_regs, obj, &key_ops, s, "gen5w.cm4-crypto-key", 0x120);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->key_regs);
    sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq);
}
static void aes_class_init(ObjectClass *klass, const void *data) {
    DeviceClass *dc = DEVICE_CLASS(klass); dc->vmsd = &aes_vmstate; device_class_set_legacy_reset(dc, aes_reset);
}
static const TypeInfo aes_type = { .name = TYPE_CM4_AES, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(CM4AES), .instance_init = aes_init, .class_init = aes_class_init };
static void aes_register(void) { type_register_static(&aes_type); }
type_init(aes_register)
