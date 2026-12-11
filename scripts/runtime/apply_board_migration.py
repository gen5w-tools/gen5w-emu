"""Extend pinned QEMU VMState for the Gen5W board and its peripherals."""


def replace(path, before, after):
    text = path.read_text()
    if after in text:
        return
    if text.count(before) != 1:
        raise RuntimeError(f'Unexpected migration layout in {path}: {before}')
    path.write_text(text.replace(before, after))


def apply(source):
    priority = '    MIG_PRI_DEFAULT,\n'
    replace(source / 'include/migration/vmstate.h', priority,
            priority + '    MIG_PRI_GEN5W_SDHCI_CONTROL, /* Before the host FIFO */\n')

    card = source / 'hw/sd/sd.c'
    replace(card, '    size_t data_size;', '    uint32_t data_size;')
    replace(card, 'static int sd_vmstate_pre_load(void *opaque)', '''static bool gen5w_transfer_needed(void *opaque)
{
    SDState *sd = opaque;

    return sd->gen5w_enumeration;
}

static int gen5w_transfer_post_load(void *opaque, int version_id)
{
    SDState *sd = opaque;

    return sd->data_size <= sizeof(sd->data) ? 0 : -EINVAL;
}

static const VMStateDescription gen5w_transfer_vmstate = {
    .name = "sd-card/gen5w-transfer",
    .version_id = 1,
    .minimum_version_id = 1,
    .needed = gen5w_transfer_needed,
    .post_load = gen5w_transfer_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32(data_size, SDState),
        VMSTATE_END_OF_LIST()
    },
};

static int sd_vmstate_pre_load(void *opaque)''')
    extcsd = '        &emmc_extcsd_vmstate,\n'
    replace(card, extcsd, extcsd + '        &gen5w_transfer_vmstate,\n')

    host = source / 'hw/sd/sdhci.c'
    replace(host, 'const VMStateDescription sdhci_vmstate = {', """static int sdhci_post_load(void *opaque, int version_id)
{
    SDHCIState *s = opaque;

    if ((s->blksize & BLOCK_SIZE_MASK) > s->buf_maxsz ||
        s->data_count > s->buf_maxsz) {
        return -EINVAL;
    }
    sdhci_update_irq(s);
    return 0;
}

const VMStateDescription sdhci_vmstate = {""")
    version = '    .name = "sdhci",\n    .version_id = 1,\n    .minimum_version_id = 1,\n'
    replace(host, version, version + '    .post_load = sdhci_post_load,\n')

    arm = source / 'target/arm/machine.c'
    replace(arm, 'const VMStateDescription vmstate_arm_cpu = {', """static bool gen5w_event_needed(void *opaque)
{
    ARMCPU *cpu = opaque;

    return cpu->gen5w_wfe_enabled;
}

static const VMStateDescription vmstate_gen5w_event = {
    .name = "cpu/gen5w-event",
    .version_id = 1,
    .minimum_version_id = 1,
    .needed = gen5w_event_needed,
    .fields = (const VMStateField[]) {
        VMSTATE_BOOL(gen5w_wfe, ARMCPU),
        VMSTATE_BOOL(gen5w_event, ARMCPU),
        VMSTATE_END_OF_LIST()
    },
};

const VMStateDescription vmstate_arm_cpu = {""")
    anchor = '        &vmstate_vfp,\n'
    replace(arm, anchor, anchor + '        &vmstate_gen5w_event,\n')

    ohci = source / 'hw/usb/hcd-ohci-sysbus.c'
    replace(ohci, 'static void ohci_sysbus_class_init', """static int ohci_sysbus_pre_load(void *opaque)
{
    OHCISysBusState *s = opaque;

    /* The optional timer subsection is absent when the source is idle. */
    timer_del(s->ohci.eof_timer);
    return 0;
}

static const VMStateDescription vmstate_ohci_sysbus = {
    .name = "sysbus-ohci",
    .version_id = 1,
    .minimum_version_id = 1,
    .pre_load = ohci_sysbus_pre_load,
    .fields = (const VMStateField[]) {
        VMSTATE_STRUCT(ohci, OHCISysBusState, 1, vmstate_ohci_state, OHCIState),
        VMSTATE_END_OF_LIST()
    },
};

static void ohci_sysbus_class_init""")
    anchor = '    dc->realize = ohci_sysbus_realize;\n'
    replace(ohci, anchor, anchor + '    dc->vmsd = &vmstate_ohci_sysbus;\n')
