/* SPDX-License-Identifier: GPL-2.0-or-later */
/* ROM/monitor-observed CBC-MAC seal engine: real AES-128 CBC, zero IV.
 * Unfused images use the public zero key; secure MAC mode uses the root
 * verification key from OTP. Unsupported modes fail without completion.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "hw/qdev-properties.h"
#include "crypto/aes.h"
#include "qemu/bswap.h"
#include "qemu/log.h"
#include "system/address-spaces.h"
#include "migration/vmstate.h"
#include "gen5w-r5-otp.h"
#define TYPE_CBC_MAC "gen5w-cbc-mac"
OBJECT_DECLARE_SIMPLE_TYPE(CBCMAC, CBC_MAC)
struct CBCMAC {
    SysBusDevice parent_obj;
    MemoryRegion regs;
    DeviceState *otp;
    uint32_t control, source, length, status, mode, result[4];
};
static bool cbc_execute(CBCMAC *s)
{
    uint8_t key[16] = {0}, iv[16] = {0};
    uint32_t secure_info = 0;
    if (s->otp && gen5w_r5_otp_read(s->otp, 0x14, &secure_info, sizeof(secure_info)) &&
        (secure_info & 1) && (secure_info & 0x1fff0000) &&
        !(secure_info & 0x0f000000) &&
        !gen5w_r5_otp_read(s->otp, 0x1940, key, 16)) {
        return false;
    }
    uint32_t length = s->length & 0xffffff;
    if (!length || (length & 15) || length > 16 * 1024 * 1024 ||
        s->mode != 0x80000000 || (s->length & 0xff000000)) {
        return false;
    }
    MemoryRegionSection section = memory_region_find(get_system_memory(), s->source, length);
    bool ram = section.mr && memory_region_is_ram(section.mr) &&
               int128_get64(section.size) >= length;
    if (section.mr) {
        memory_region_unref(section.mr);
    }
    if (!ram) {
        qemu_log_mask(LOG_GUEST_ERROR, "CBC-MAC source is not contiguous RAM\n");
        return false;
    }
    g_autofree uint8_t *input = g_malloc(length);
    if (address_space_read(&address_space_memory, s->source,
                           MEMTXATTRS_UNSPECIFIED, input, length) != MEMTX_OK) {
        return false;
    }
    AES_KEY aes;
    if (AES_set_encrypt_key(key, 128, &aes) != 0) {
        return false;
    }
    for (uint32_t offset = 0; offset < length; offset += 16) {
        uint8_t block[16];
        for (unsigned i = 0; i < 16; i++) {
            block[i] = input[offset + i] ^ iv[i];
        }
        AES_encrypt(block, iv, &aes);
    }
    for (unsigned i = 0; i < 4; i++) {
        s->result[i] = ldl_be_p(iv + i * 4);
    }
    return true;
}
static MemTxResult cbc_read(void *opaque, hwaddr off, uint64_t *value,
                            unsigned size, MemTxAttrs attrs)
{
    CBCMAC *s = opaque;
    switch (off) {
    case 0: *value = s->control; return MEMTX_OK;
    case 4: *value = s->source; return MEMTX_OK;
    case 0xc: *value = s->length; return MEMTX_OK;
    case 0x10: *value = s->status; return MEMTX_OK;
    case 0x100: *value = s->mode; return MEMTX_OK;
    case 0x110: case 0x114: case 0x118: case 0x11c:
        *value = s->result[(off - 0x110) / 4]; return MEMTX_OK;
    default: return MEMTX_DECODE_ERROR;
    }
}
static MemTxResult cbc_write(void *opaque, hwaddr off, uint64_t value,
                             unsigned size, MemTxAttrs attrs)
{
    CBCMAC *s = opaque;
    switch (off) {
    case 0:
        s->control = value;
        if (value & 1) {
            s->status = 0;
            if (!cbc_execute(s)) {
                qemu_log_mask(LOG_GUEST_ERROR, "CBC-MAC rejected source=0x%x length=0x%x mode=0x%x\n",
                              s->source, s->length, s->mode);
                return MEMTX_ERROR;
            }
            s->status = 1u << 29;
            s->control &= ~1u;
        }
        return MEMTX_OK;
    case 4: s->source = value; return MEMTX_OK;
    case 0xc: s->length = value; return MEMTX_OK;
    case 0x10: s->status &= ~value; return MEMTX_OK;
    case 0x100: s->mode = value; return MEMTX_OK;
    default: return MEMTX_DECODE_ERROR;
    }
}
static const MemoryRegionOps cbc_ops = {
    .read_with_attrs = cbc_read, .write_with_attrs = cbc_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static void cbc_reset(DeviceState *dev)
{
    CBCMAC *s = CBC_MAC(dev);
    s->control = s->source = s->length = s->status = s->mode = 0;
    memset(s->result, 0, sizeof(s->result));
}
static const VMStateDescription cbc_vmstate = {
    .name = TYPE_CBC_MAC, .version_id = 1, .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32(control, CBCMAC), VMSTATE_UINT32(source, CBCMAC),
        VMSTATE_UINT32(length, CBCMAC), VMSTATE_UINT32(status, CBCMAC),
        VMSTATE_UINT32(mode, CBCMAC), VMSTATE_UINT32_ARRAY(result, CBCMAC, 4),
        VMSTATE_END_OF_LIST()
    },
};
static void cbc_init(Object *obj)
{
    CBCMAC *s = CBC_MAC(obj);
    memory_region_init_io(&s->regs, obj, &cbc_ops, s, TYPE_CBC_MAC, 0x120);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
}
static const Property cbc_properties[] = {
    DEFINE_PROP_LINK("otp", CBCMAC, otp, "gen5w-r5-otp", DeviceState *),
};
static void cbc_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    device_class_set_legacy_reset(dc, cbc_reset);
    device_class_set_props(dc, cbc_properties);
    dc->vmsd = &cbc_vmstate;
}
static const TypeInfo cbc_type = {
    .name = TYPE_CBC_MAC, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(CBCMAC), .instance_init = cbc_init,
    .class_init = cbc_class_init,
};
static void cbc_register(void) { type_register_static(&cbc_type); }
type_init(cbc_register)
