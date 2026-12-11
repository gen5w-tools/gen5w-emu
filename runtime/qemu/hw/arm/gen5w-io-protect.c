/* SPDX-License-Identifier: GPL-2.0-or-later */
/* TCC803x I/O Protect base register. The TCC805x memory map places the
 * Protect aperture at 0x16052000. DiPO and its sibling native libraries use
 * a small platform self-test here: writing 0x3f at +0x00 makes the response
 * at +0x0c read as 6 on the next read. One write is sufficient; DiPO repeats
 * it redundantly and then reads +0x08 as a 64-bit value. Model only this
 * externally observed register bank; the rest of the aperture and any
 * internal protection-policy side effects remain unimplemented.
 */
#include "qemu/osdep.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"

#define TYPE_GEN5W_IO_PROTECT "gen5w-io-protect"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WIOProtect, GEN5W_IO_PROTECT)

struct Gen5WIOProtect {
    SysBusDevice parent_obj;
    MemoryRegion regs;
    uint32_t words[4];
};

static uint64_t io_protect_read(void *opaque, hwaddr off, unsigned size)
{
    return GEN5W_IO_PROTECT(opaque)->words[off / 4];
}

static void io_protect_write(void *opaque, hwaddr off, uint64_t value,
                             unsigned size)
{
    Gen5WIOProtect *s = GEN5W_IO_PROTECT(opaque);
    s->words[off / 4] = value;
    if (off == 0 && (uint32_t)value == 0x3f) {
        s->words[3] = 6;
    }
}

static const MemoryRegionOps io_protect_ops = {
    .read = io_protect_read,
    .write = io_protect_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 8,
               .unaligned = false },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void io_protect_reset(DeviceState *dev)
{
    memset(GEN5W_IO_PROTECT(dev)->words, 0,
           sizeof(GEN5W_IO_PROTECT(dev)->words));
}

static const VMStateDescription io_protect_vmstate = {
    .name = TYPE_GEN5W_IO_PROTECT,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(words, Gen5WIOProtect, 4),
        VMSTATE_END_OF_LIST()
    },
};

static void io_protect_init(Object *obj)
{
    Gen5WIOProtect *s = GEN5W_IO_PROTECT(obj);
    memory_region_init_io(&s->regs, obj, &io_protect_ops, s,
                          TYPE_GEN5W_IO_PROTECT, sizeof(s->words));
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
}

static void io_protect_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    device_class_set_legacy_reset(dc, io_protect_reset);
    dc->vmsd = &io_protect_vmstate;
}

static const TypeInfo io_protect_type = {
    .name = TYPE_GEN5W_IO_PROTECT,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WIOProtect),
    .instance_init = io_protect_init,
    .class_init = io_protect_class_init,
};

static void io_protect_register(void)
{
    type_register_static(&io_protect_type);
}
type_init(io_protect_register)
