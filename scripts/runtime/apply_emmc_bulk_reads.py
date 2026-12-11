"""Batch fixed eMMC DMA reads while keeping the existing card state machine."""
from pathlib import Path


def apply(source):
    root = Path(source)
    edits = (
        ('include/hw/sd/sd.h', '    uint8_t (*read_byte)(SDState *sd);',
         '''    uint8_t (*read_byte)(SDState *sd);
    size_t (*read_blocks)(SDState *sd, uint8_t *data, size_t length);'''),
        ('hw/sd/core.c',
         '''        for (size_t i = 0; i < length; i++) {
            data[i] = sc->read_byte(card);''',
         '''        size_t offset = 0;

        if (sc->read_blocks && !trace_event_get_state_backends(TRACE_SDBUS_READ)) {
            offset = sc->read_blocks(card, data, length);
        }
        for (size_t i = offset; i < length; i++) {
            data[i] = sc->read_byte(card);'''),
        ('hw/sd/sd.c', 'static uint8_t sd_read_byte(SDState *sd)\n',
         '''static void sd_finish_read_block(SDState *sd, uint32_t length)
{
    sd->data_start += length;
    sd->data_offset = 0;
    if (sd->multi_blk_cnt && --sd->multi_blk_cnt == 0) {
        sd->state = sd_transfer_state;
    }
}

/* The SDHCI FIFO asks for a block at a time. Check media at the start of
 * each block and copy the available span, including a partial FIFO read.
 * Commands with other data layouts and byte-level tracing use read_byte. */
static size_t sd_emmc_read_blocks(SDState *sd, uint8_t *data, size_t length)
{
    size_t done = 0;

    if (!sd_is_emmc(sd) || sd->current_cmd != 18 ||
        trace_event_get_state_backends(TRACE_SDCARD_READ_DATA)) {
        return 0;
    }
    while (done < length && sd->state == sd_sendingdata_state &&
           !(sd->card_status & (ADDRESS_ERROR | WP_VIOLATION)) &&
           sd->blk && blk_is_inserted(sd->blk)) {
        uint32_t block = sd_blk_len(sd);
        if (!block || sd->data_offset >= block) {
            break;
        }
        if (!sd->data_offset) {
            if (!address_in_range(sd, "READ_MULTIPLE_BLOCK",
                                  sd->data_start, block)) {
                /* The byte path returns zero without advancing on an error. */
                memset(data + done, 0, length - done);
                return length;
            }
            sd_blk_read(sd, sd->data_start, block);
        }
        size_t count = MIN(length - done, block - sd->data_offset);
        memcpy(data + done, sd->data + sd->data_offset, count);
        done += count;
        sd->data_offset += count;
        if (sd->data_offset == block) {
            sd_finish_read_block(sd, block);
        }
    }
    return done;
}

static uint8_t sd_read_byte(SDState *sd)
'''),
        ('hw/sd/sd.c',
         '''            sd->data_start += io_len;
            sd->data_offset = 0;

            if (sd->multi_blk_cnt != 0) {
                if (--sd->multi_blk_cnt == 0) {
                    /* Stop! */
                    sd->state = sd_transfer_state;
                    break;
                }
            }''',
         '''            sd_finish_read_block(sd, io_len);'''),
        ('hw/sd/sd.c', '    sc->read_byte = sd_read_byte;',
         '''    sc->read_byte = sd_read_byte;
    sc->read_blocks = sd_emmc_read_blocks;'''),
        ('hw/sd/sd.c', '    uint32_t multi_blk_cnt;',
         '''    uint32_t multi_blk_cnt;
    /* Derived CMD18 read-ahead for counted user-area transfers. */
    uint64_t emmc_read_ahead_next;
    uint8_t emmc_read_ahead[16 * KiB];
    size_t emmc_read_ahead_size, emmc_read_ahead_offset;'''),
        ('hw/sd/sd.c', '    sd->cmd_line = true;\n    sd->multi_blk_cnt = 0;',
         '''    sd->cmd_line = true;
    sd->multi_blk_cnt = 0;
    sd->emmc_read_ahead_size = 0;'''),
        ('hw/sd/sd.c',
         '''static int sd_vmstate_pre_load(void *opaque)
{
    SDState *sd = opaque;
''',
         '''static int sd_vmstate_pre_load(void *opaque)
{
    SDState *sd = opaque;

    sd->emmc_read_ahead_size = 0;
'''),
        ('hw/sd/sd.c',
         '''    /* CMD23 (set block count) must be immediately followed by CMD18 or CMD25''',
         '''    sd->emmc_read_ahead_size = 0;

    /* CMD23 (set block count) must be immediately followed by CMD18 or CMD25'''),
        ('hw/sd/sd.c',
         '''/* The SDHCI FIFO asks for a block at a time. Check media at the start of''',
         '''static void sd_emmc_read_block(SDState *sd, uint32_t block)
{
    bool trace_blocks = trace_event_get_state_backends(TRACE_SDCARD_READ_BLOCK);
    if (sd->emmc_read_ahead_next != sd->data_start || trace_blocks) {
        sd->emmc_read_ahead_size = 0;
    }
    if (sd->emmc_read_ahead_size == 0 && sd->multi_blk_cnt > 1 &&
        (sd->ext_csd[EXT_CSD_PART_CONFIG] & EXT_CSD_PART_CONFIG_ACC_MASK) ==
            EXT_CSD_PART_CONFIG_ACC_DEFAULT &&
        (!sd->gen5w_enumeration || sd->gen5w_partition_reads) &&
        !trace_blocks) {
        /* CMD23 identifies the bytes requested by the guest. Cap the
         * backing read at the card end and at a small fixed buffer. */
        uint32_t count = MIN(sd->multi_blk_cnt, sizeof(sd->emmc_read_ahead) / block);
        count = MIN(count, (sd->size - sd->data_start) / block);
        size_t bytes = count * block;

        if (count > 1 &&
            blk_pread(sd->blk, sd->data_start + sd_bootpart_offset(sd), bytes,
                      sd->emmc_read_ahead, 0) >= 0) {
            sd->emmc_read_ahead_size = bytes;
            sd->emmc_read_ahead_offset = 0;
        }
    }
    if (sd->emmc_read_ahead_size >= block) {
        memcpy(sd->data, sd->emmc_read_ahead + sd->emmc_read_ahead_offset, block);
        sd->emmc_read_ahead_next = sd->data_start + block;
        sd->emmc_read_ahead_offset += block;
        sd->emmc_read_ahead_size -= block;
    } else {
        sd_blk_read(sd, sd->data_start, block);
    }
}

/* The SDHCI FIFO asks for a block at a time. Check media at the start of'''),
        ('hw/sd/sd.c', '            sd_blk_read(sd, sd->data_start, block);',
         '            sd_emmc_read_block(sd, block);'),
    )
    for filename, before, after in edits:
        path = root / filename
        text = path.read_text()
        if (before == 'static uint8_t sd_read_byte(SDState *sd)\n' and
                'static size_t sd_emmc_read_blocks(' in text):
            continue
        if after in text:
            continue
        if text.count(before) != 1:
            raise RuntimeError(f'eMMC bulk read hook mismatch: {filename}')
        path.write_text(text.replace(before, after, 1))
