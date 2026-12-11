/* SPDX-License-Identifier: GPL-2.0-or-later */
/* ROM-observed OTP protocol. Without an image this is a fresh virtual OTP,
 * not a physical-board fuse capture. Guest programming only sets bits and the
 * contents survive device reset. Captured images are immutable by default;
 * persistent app-owned images atomically save each programming operation. */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "hw/qdev-properties.h"
#include "qemu/bswap.h"
#include "qemu/log.h"
#include "qapi/error.h"
#include "migration/vmstate.h"
#include "gen5w-r5-otp.h"
#define TYPE_R5_OTP "gen5w-r5-otp"
OBJECT_DECLARE_SIMPLE_TYPE(R5OTP, R5_OTP)
struct R5OTP {
    SysBusDevice parent_obj;
    MemoryRegion regs, gate_reg, control_regs[2];
    uint32_t clear_control[2];
    uint32_t gate;
    char *image;
    bool persistent;
    uint8_t *data;
    uint32_t address, status, value[8], program[8];
};
bool gen5w_r5_otp_read(DeviceState *dev, uint32_t offset, void *out, size_t len)
{
    R5OTP *s = R5_OTP(dev);
    if (!s->data || offset > 65536 || len > 65536 - offset) {
        return false;
    }
    memcpy(out, s->data + offset, len);
    return true;
}
static int otp_persist(R5OTP *s)
{
    if (!s->persistent) { return 0; }
    GError *error = NULL;
    if (!g_file_set_contents(s->image, (const gchar *)s->data, 65536, &error)) {
        qemu_log_mask(LOG_UNIMP, "R5 OTP persistence failed: %s\n", error->message);
        g_error_free(error);
        return -1;
    }
    return 0;
}
static MemTxResult otp_read(void *opaque, hwaddr off, uint64_t *value,
                            unsigned size, MemTxAttrs attrs)
{
    R5OTP *s = opaque;
    if (off >= 0x20 && off <= 0x3c) {
        if ((uint64_t)s->address + off - 0x20 > 0xfffc) { return MEMTX_ERROR; }
        *value = s->value[(off - 0x20) / 4];
        return MEMTX_OK;
    }
    switch (off) {
    case 4: case 8: *value = 0; return MEMTX_OK; /* Last operation error flags. */
    case 0x10: *value = s->address; return MEMTX_OK;
    case 0x14: *value = s->status; return MEMTX_OK;
    default: return MEMTX_DECODE_ERROR;
    }
}
static MemTxResult otp_write(void *opaque, hwaddr off, uint64_t value,
                             unsigned size, MemTxAttrs attrs)
{
    R5OTP *s = opaque;
    if (off == 0x10) {
        s->address = value;
        return MEMTX_OK;
    }
    if (off == 0x14 && value == 0xf1) {
        if ((s->address & 3) || s->address > 0xfffc) {
            return MEMTX_ERROR;
        }
        for (unsigned i = 0; i < 8; i++) {
            s->value[i] = s->address + i * 4 <= 0xfffc ?
                          ldl_le_p(s->data + s->address + i * 4) : 0;
        }
        s->status = 0x10000;
        return MEMTX_OK;
    }
    if (off >= 0x40 && off <= 0x5c) {
        s->program[(off - 0x40) / 4] = value;
        return MEMTX_OK;
    }
    if (off == 0x14 && value == 0xa1) {
        if ((s->image && !s->persistent) || (s->gate & 8) ||
            (s->address & 3) || s->address > 0xffe0) {
            return MEMTX_ERROR;
        }
        uint8_t previous[32];
        memcpy(previous, s->data + s->address, sizeof(previous));
        for (unsigned i = 0; i < 8; i++) {
            uint8_t *destination = s->data + s->address + i * 4;
            stl_le_p(destination, ldl_le_p(destination) | s->program[i]);
        }
        if (otp_persist(s) < 0) {
            memcpy(s->data + s->address, previous, sizeof(previous));
            return MEMTX_ERROR;
        }
        s->status = 0x10000;
        return MEMTX_OK;
    }
    qemu_log_mask(LOG_UNIMP, "R5 OTP unsupported write +0x%" HWADDR_PRIx " value=0x%" PRIx64 "\n", off, value);
    return MEMTX_DECODE_ERROR;
}
/* The supplied ROM clears bit 3 at 0x19101000 before programming. This
 * narrow control latch gates virtual OTP writes; other CM controls stay holes.
 */
static uint64_t gate_read(void *opaque, hwaddr off, unsigned size)
{
    return ((R5OTP *)opaque)->gate;
}
static void gate_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    ((R5OTP *)opaque)->gate = value;
}
static MemTxResult clear_write(void *opaque, hwaddr off, uint64_t value, unsigned size, MemTxAttrs attrs)
{
    /* Stock early loader clears these CM secure-control words before its
     * OTP provisioning write. Only the observed zero operation is supported. */
    if (value) { return MEMTX_ERROR; }
    *(uint32_t *)opaque = value;
    return MEMTX_OK;
}
static const MemoryRegionOps clear_ops = {
    .write_with_attrs = clear_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static const MemoryRegionOps gate_ops = {
    .read = gate_read, .write = gate_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static const MemoryRegionOps otp_ops = {
    .read_with_attrs = otp_read, .write_with_attrs = otp_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static void otp_reset(DeviceState *dev)
{
    R5OTP *s = R5_OTP(dev);
    s->gate = 8; /* Virtual OTP starts write-protected. */
    s->address = s->status = 0;
    memset(s->clear_control, 0, sizeof(s->clear_control));
    memset(s->value, 0, sizeof(s->value));
    memset(s->program, 0, sizeof(s->program));
}
static void otp_realize(DeviceState *dev, Error **errp)
{
    R5OTP *s = R5_OTP(dev);
    if (s->persistent && !s->image) {
        error_setg(errp, "persistent R5 OTP requires an app-owned image");
        return;
    }
    if (s->image) {
        gchar *bytes = NULL;
        gsize length = 0;
        GError *error = NULL;
        if (!g_file_get_contents(s->image, &bytes, &length, &error)) {
            error_setg(errp, "cannot read R5 OTP image: %s", error->message);
            g_error_free(error);
            return;
        }
        if (length != 65536) {
            g_free(bytes);
            error_setg(errp, "R5 OTP image must contain exactly 65536 logical OTP bytes");
            return;
        }
        s->data = (uint8_t *)bytes;
    } else {
        s->data = g_malloc0(65536);
    }
}
static void otp_finalize(Object *obj)
{
    g_free(R5_OTP(obj)->data);
}
static int otp_post_load(void *opaque, int version_id)
{
    /* A restored machine snapshot also restores the persistent file, keeping
     * the next cold process start consistent with the restored guest. */
    return otp_persist((R5OTP *)opaque) < 0 ? -1 : 0;
}
static const VMStateDescription otp_vmstate = {
    .name = TYPE_R5_OTP, .version_id = 1, .minimum_version_id = 1,
    .post_load = otp_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(clear_control, R5OTP, 2),
        VMSTATE_UINT32(gate, R5OTP), VMSTATE_UINT32(address, R5OTP), VMSTATE_UINT32(status, R5OTP),
        VMSTATE_UINT32_ARRAY(value, R5OTP, 8),
        VMSTATE_UINT32_ARRAY(program, R5OTP, 8),
        VMSTATE_BUFFER_POINTER_UNSAFE(data, R5OTP, 1, 65536),
        VMSTATE_END_OF_LIST()
    },
};
static const Property otp_properties[] = {
    DEFINE_PROP_STRING("image", R5OTP, image),
    DEFINE_PROP_BOOL("persistent", R5OTP, persistent, false),
};
static void otp_init(Object *obj)
{
    R5OTP *s = R5_OTP(obj);
    memory_region_init_io(&s->regs, obj, &otp_ops, s, TYPE_R5_OTP, 0x100);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
    memory_region_init_io(&s->gate_reg, obj, &gate_ops, s, "gen5w.otp-gate", 4);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->gate_reg);
    for (unsigned i = 0; i < 2; i++) {
        memory_region_init_io(&s->control_regs[i], obj, &clear_ops, &s->clear_control[i], "gen5w.otp-clear-control", 4);
        sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->control_regs[i]);
    }
}
static void otp_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    dc->realize = otp_realize;
    device_class_set_legacy_reset(dc, otp_reset);
    device_class_set_props(dc, otp_properties);
    dc->vmsd = &otp_vmstate;
}
static const TypeInfo otp_type = {
    .name = TYPE_R5_OTP, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(R5OTP), .instance_init = otp_init,
    .instance_finalize = otp_finalize, .class_init = otp_class_init,
};
static void otp_register(void) { type_register_static(&otp_type); }
type_init(otp_register)
