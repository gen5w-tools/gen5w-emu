"""Connect the Gen5W peripheral model to QEMU's DWC2 host core."""
from pathlib import Path


def apply(source):
    root = Path(source)
    header = root / 'hw/usb/hcd-dwc2.h'
    core = root / 'hw/usb/hcd-dwc2.c'
    edits = (
        (header, 'struct DWC2State {\n', '''typedef struct DWC2Gen5WGadget DWC2Gen5WGadget;

struct DWC2State {
'''),
        (header, '    qemu_irq irq;\n', '''    qemu_irq irq;
    bool irq_level;
    CharBackend adb;
    DWC2Gen5WGadget *gadget;
'''),
        (header, '#include "system/dma.h"\n',
         '#include "system/dma.h"\n#include "chardev/char-fe.h"\n'),
        (core, '#include "hw/qdev-properties.h"\n',
         '#include "hw/qdev-properties.h"\n#include "hw/qdev-properties-system.h"\n'),
        (core, '    static int oldlevel;\n', ''),
        (core, '''    if (level != oldlevel) {
        oldlevel = level;''', '''    if (level != s->irq_level) {
        s->irq_level = level;'''),
        (core, 'static const char *glbregnm[] = {\n',
         '#include "../arm/gen5w-dwc2-gadget.inc"\n\nstatic const char *glbregnm[] = {\n'),
        (core, '''    *mmio = val;

    if (iflg) {''', '''    *mmio = val;
    if (s->gadget) {
        if (addr == GUSBCFG) {
            gen5w_usb_role(s);
        } else if (addr == GOTGINT) {
            *mmio = old & ~orig;
            s->gintsts = *mmio ? s->gintsts : s->gintsts & ~GINTSTS_OTGINT;
            iflg = 1;
        }
        gen5w_usb_schedule(s);
    }

    if (iflg) {'''),
        (core, '''    case HSOTG_REG(0x104) ... HSOTG_REG(0x3fc):
        /* Gadget-mode registers, just return 0 for now */
        val = 0;''', '''    case HSOTG_REG(0x104) ... HSOTG_REG(0x3fc):
        /* Device transmit FIFO sizing */
        val = s->gadget && addr < 0x104 + sizeof(s->gadget->fifo)
              ? s->gadget->fifo[(addr - 0x104) / 4] : 0;'''),
        (core, '''        /* Gadget-mode registers, do nothing for now */
        break;
    case HSOTG_REG(0x400)''', '''        if (s->gadget && addr < 0x104 + sizeof(s->gadget->fifo)) {
            s->gadget->fifo[(addr - 0x104) / 4] = val;
        }
        break;
    case HSOTG_REG(0x400)'''),
        (core, '''    case HSOTG_REG(0x800) ... HSOTG_REG(0xdfc):
        /* Gadget-mode registers, just return 0 for now */
        val = 0;''', '''    case HSOTG_REG(0x800) ... HSOTG_REG(0xdfc):
        val = s->gadget ? gen5w_usb_gadget_read(s, addr) : 0;'''),
        (core, '''    case HSOTG_REG(0x800) ... HSOTG_REG(0xdfc):
        /* Gadget-mode registers, do nothing for now */''', '''    case HSOTG_REG(0x800) ... HSOTG_REG(0xdfc):
        if (s->gadget) {
            gen5w_usb_gadget_write(s, addr, val);
        }'''),
        (core, '''    uint64_t val;

    switch (addr) {''', '''    DWC2State *s = ptr;
    uint64_t val;

    switch (addr) {'''),
        (core, '''                             unsigned size)
{
    switch (addr) {''', '''                             unsigned size)
{
    DWC2State *s = ptr;

    switch (addr) {'''),
        (core, '''    s->hptxfsiz = 500 << FIFOSIZE_DEPTH_SHIFT;''', '''    if (s->gadget) {
        gen5w_usb_gadget_reset(s);
    }

    s->hptxfsiz = 500 << FIFOSIZE_DEPTH_SHIFT;'''),
        (core, '''    sysbus_init_irq(sbd, &s->irq);
}

static void dwc2_init''', '''    sysbus_init_irq(sbd, &s->irq);
    gen5w_usb_gadget_realize(s);
}

static void dwc2_unrealize(DeviceState *dev)
{
    gen5w_usb_gadget_unrealize(DWC2_USB(dev));
}

static void dwc2_init'''),
        (core, '''    dc->realize = dwc2_realize;''', '''    dc->realize = dwc2_realize;
    dc->unrealize = dwc2_unrealize;'''),
        (core, '''    .name = "dwc2",
    .version_id = 1,
    .minimum_version_id = 1,''', '''    .name = "dwc2",
    .version_id = 1,
    .minimum_version_id = 1,
    .pre_save = gen5w_usb_pre_save,
    .subsections = (const VMStateDescription * const []) {
        &gen5w_usb_gadget_vmstate,
        NULL
    },'''),
        (core, '''static const Property dwc2_usb_properties[] = {''', '''static const Property dwc2_usb_properties[] = {
    DEFINE_PROP_CHR("adb-chardev", DWC2State, adb),'''),
    )
    files = {path: path.read_text() for path in (header, core)}
    for path, before, after in edits:
        contents = files[path]
        if after and after in contents:
            continue
        if not after and before not in contents:
            continue
        if contents.count(before) != 1:
            raise RuntimeError(f'DWC2 gadget patch anchor changed: {path}: {before}')
        files[path] = contents.replace(before, after, 1)
    for path, contents in files.items():
        if path.read_text() != contents:
            path.write_text(contents)

    traces = root / 'hw/usb/trace-events'
    contents = traces.read_text()
    events = (
        'usb_dwc2_gadget_stage(const char *stage) "%s"\n'
        'usb_dwc2_gadget_transfer(unsigned ep, bool in, unsigned length, unsigned remaining) "ep=%u in=%d length=%u remaining=%#x"\n'
        'usb_dwc2_gadget_reg(uint64_t addr, uint32_t value, bool write) "addr=0x%" PRIx64 " val=0x%08x write=%d"\n'
    )
    if events not in contents:
        traces.write_text(contents + '\n' + events)
