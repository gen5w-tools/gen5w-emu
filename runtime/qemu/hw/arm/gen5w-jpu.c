/* SPDX-License-Identifier: GPL-2.0-or-later */
/* TCC803x Chips&Media JPU baseline JPEG decode model.
 * Register layout: vendor libjpu instruction traces, independently matched to
 * starfive-tech/soft_3rdpart codaj12/jpuapi/regdefine.h (see bring-up README).
 * Full JPEG headers supply tables to libjpeg; independently reprogramming the
 * table ports, streaming refill, encoding, rotation and scaling are unsupported.
 * No cycle-accurate BBC/GBU engine is modeled. */
#include "qemu/osdep.h"
#include "hw/irq.h"
#include "hw/sysbus.h"
#include "qemu/log.h"
#include "migration/vmstate.h"
#include "system/address-spaces.h"
#include "system/dma.h"
#include <jpeglib.h>
#include <setjmp.h>
#define TYPE_GEN5W_JPU "gen5w-tcc803x-jpu"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WJpu, GEN5W_JPU)
struct Gen5WJpu {
    SysBusDevice parent_obj;
    MemoryRegion regs;
    qemu_irq irq;
    uint32_t words[0x300 / 4];
};
static void jpu_update_irq(Gen5WJpu *s)
{
    qemu_set_irq(s->irq, !!(s->words[0x04 / 4] & 3));
}
typedef struct JpuJpegError {
    struct jpeg_error_mgr base;
    jmp_buf jump;
} JpuJpegError;
static void jpu_jpeg_error(j_common_ptr c)
{
    JpuJpegError *e = (JpuJpegError *)c->err;
    longjmp(e->jump, 1);
}
/* Decode the programmed bitstream into the programmed planar frame buffers.
 * The synchronous completion model omits throughput and bus contention.
 * No firmware addresses or logo bytes are embedded in this device. */
static bool jpu_decode(Gen5WJpu *s)
{
    struct jpeg_decompress_struct *c = g_new0(struct jpeg_decompress_struct, 1);
    JpuJpegError e;
    uint8_t *stream = g_malloc(0x100000);
    uint32_t base = s->words[0x230/4];
    bool ok = false;
    c->err = jpeg_std_error(&e.base);
    e.base.error_exit = jpu_jpeg_error;
    if (setjmp(e.jump)) { goto done; }
    jpeg_create_decompress(c);
    if (dma_memory_read(&address_space_memory, base, stream, 0x100000,
                        MEMTXATTRS_UNSPECIFIED) != MEMTX_OK) { goto done; }
    jpeg_mem_src(c, stream, 0x100000);
    jpeg_read_header(c, TRUE);
    if (c->progressive_mode || c->jpeg_color_space != JCS_YCbCr || c->num_components != 3 ||
        c->image_width > 4096 || c->image_height > 4096 ||
        s->words[0x1c/4] || s->words[0x20/4] || s->words[0x30/4] ||
        (s->words[0x10/4] & 8)) { goto done; }
    c->raw_data_out = TRUE;
    jpeg_start_decompress(c);
    JSAMPARRAY planes[3];
    for (unsigned i = 0; i < 3; i++) {
        jpeg_component_info *ci = &c->comp_info[i];
        planes[i] = (*c->mem->alloc_sarray)((j_common_ptr)c, JPOOL_IMAGE,
                        ci->width_in_blocks * DCTSIZE, ci->v_samp_factor * DCTSIZE);
    }
    unsigned block = 0;
    while (c->output_scanline < c->output_height) {
        if (!jpeg_read_raw_data(c, planes, c->max_v_samp_factor * DCTSIZE)) { goto done; }
        for (unsigned i = 0; i < 3; i++) {
            jpeg_component_info *ci = &c->comp_info[i];
            unsigned rows = ci->v_samp_factor * DCTSIZE;
            uint32_t dst = s->words[(0x34 + 4*i)/4];
            uint32_t stride = s->words[(i ? 0x68 : 0x64)/4];
            if (stride < ci->downsampled_width || stride > 16384) { goto done; }
            for (unsigned row = 0; row < rows; row++) {
                unsigned y = block * rows + row;
                if (y >= ci->downsampled_height) { break; }
                if (dma_memory_write(&address_space_memory, (uint64_t)dst + y * stride,
                                     planes[i][row], ci->downsampled_width,
                                     MEMTXATTRS_UNSPECIFIED) != MEMTX_OK) { goto done; }
            }
        }
        block++;
    }
    jpeg_finish_decompress(c);
    uint32_t consumed = c->src->next_input_byte - stream;
    s->words[0x118/4] = consumed * 8;
    s->words[0x210/4] = base + consumed;
    ok = e.base.num_warnings == 0;
done:
    jpeg_destroy_decompress(c);
    g_free(c);
    g_free(stream);
    return ok;
}
static uint64_t jpu_read(void *opaque, hwaddr addr, unsigned size)
{
    Gen5WJpu *s = opaque;

    return s->words[addr/4];
}
static void jpu_write(void *opaque, hwaddr addr, uint64_t value, unsigned size)
{
    Gen5WJpu *s = opaque;
    qemu_log_mask(LOG_UNIMP, "gen5w-jpu: write 0x%x = 0x%x\n", (unsigned)addr, (unsigned)value);
    if (addr != 4) { s->words[addr/4] = value; }
    if (addr == 0 && value & 2) { s->words[0] = 0; }
    if (addr == 4) { s->words[1] &= ~(uint32_t)value; }
    if (addr == 0 && value & 1) {
        s->words[1] = jpu_decode(s) ? 1 : 2;
        s->words[0] = 0;
    }
    jpu_update_irq(s);
}
static bool jpu_accepts(void *opaque, hwaddr addr, unsigned size, bool write,
                         MemTxAttrs attrs)
{
    if (size != 4 || (addr & 3)) { return false; }
    /* Named CODA JPEG control, table ports, GBU and BBC words only. */
    return addr <= 0x74 || (addr >= 0x80 && addr <= 0x88) ||
        (addr >= 0x90 && addr <= 0x98) || (addr >= 0xa0 && addr <= 0xa8) ||
        (addr >= 0xb0 && addr <= 0xb8) || addr == 0xc0 || addr == 0xc8 ||
        (addr >= 0xf0 && addr <= 0x104) || (addr >= 0x110 && addr <= 0x12c) ||
        (addr >= 0x140 && addr <= 0x14c) || addr == 0x158 ||
        addr == 0x160 || addr == 0x164 || (addr >= 0x208 && addr <= 0x238);
}
static const MemoryRegionOps jpu_ops = {
    .read = jpu_read, .write = jpu_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4, .unaligned = false, .accepts = jpu_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};
static void jpu_reset(DeviceState *dev)
{
    Gen5WJpu *s = GEN5W_JPU(dev);
    memset(s->words, 0, sizeof(s->words));
    qemu_set_irq(s->irq, 0);
}
static int jpu_post_load(void *opaque, int version_id)
{
    Gen5WJpu *s = opaque;
    jpu_update_irq(s);
    return 0;
}
static const VMStateDescription jpu_vmstate = {
    .name = TYPE_GEN5W_JPU, .version_id = 1, .minimum_version_id = 1,
    .post_load = jpu_post_load,
    .fields = (const VMStateField[]) { VMSTATE_UINT32_ARRAY(words, Gen5WJpu, 0x300/4), VMSTATE_END_OF_LIST() },
};
static void jpu_init(Object *obj)
{
    Gen5WJpu *s = GEN5W_JPU(obj);
    memory_region_init_io(&s->regs, obj, &jpu_ops, s, "gen5w.jpu", 0x300);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
    sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq);
}
static void jpu_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    device_class_set_legacy_reset(dc, jpu_reset);
    dc->vmsd = &jpu_vmstate;
}
static const TypeInfo jpu_type = { .name = TYPE_GEN5W_JPU, .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WJpu), .instance_init = jpu_init, .class_init = jpu_class_init };
static void jpu_register(void) { type_register_static(&jpu_type); }
type_init(jpu_register)
