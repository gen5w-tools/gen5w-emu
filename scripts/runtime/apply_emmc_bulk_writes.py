"""Batch eMMC FIFO writes without per-byte media checks."""
from pathlib import Path


def apply(source):
    root = Path(source)
    edits = (
        ('include/hw/sd/sd.h', '    void (*write_byte)(SDState *sd, uint8_t value);',
         '''    void (*write_byte)(SDState *sd, uint8_t value);
    size_t (*write_blocks)(SDState *sd, const uint8_t *data, size_t length);'''),
        ('hw/sd/core.c',
         '''        for (size_t i = 0; i < length; i++) {
            trace_sdbus_write(sdbus_name(sdbus), data[i]);''',
         '''        size_t offset = 0;

        if (sc->write_blocks && !trace_event_get_state_backends(TRACE_SDBUS_WRITE)) {
            offset = sc->write_blocks(card, data, length);
        }
        for (size_t i = offset; i < length; i++) {
            trace_sdbus_write(sdbus_name(sdbus), data[i]);'''),
        ('hw/sd/sd.c', 'static void sd_write_byte(SDState *sd, uint8_t value)\n',
         '''static bool sd_start_write_block(SDState *sd)
{
    if (!address_in_range(sd, "WRITE_MULTIPLE_BLOCK",
                          sd->data_start, sd->blk_len)) {
        return false;
    }
    if (sd->size <= SDSC_MAX_CAPACITY && sd_wp_addr(sd, sd->data_start)) {
        sd->card_status |= WP_VIOLATION;
        return false;
    }
    return true;
}

static void sd_finish_write_block(SDState *sd)
{
    /* TODO: Check CRC before committing */
    sd->state = sd_programming_state;
    sd_blk_write(sd, sd->data_start, sd->data_offset);
    sd->blk_written++;
    sd->data_start += sd->blk_len;
    sd->data_offset = 0;
    sd->csd[14] |= 0x40;
    sd->state = sd->multi_blk_cnt && --sd->multi_blk_cnt == 0 ?
                sd_transfer_state : sd_receivingdata_state;
}

static size_t sd_emmc_write_blocks(SDState *sd, const uint8_t *data, size_t length)
{
    size_t done = 0;

    if (!sd_is_emmc(sd) || sd->current_cmd != 25 ||
        trace_event_get_state_backends(TRACE_SDCARD_WRITE_DATA)) {
        return 0;
    }
    while (done < length && sd->state == sd_receivingdata_state &&
           !(sd->card_status & (ADDRESS_ERROR | WP_VIOLATION)) &&
           sd->blk && blk_is_inserted(sd->blk)) {
        if (sd->data_offset >= sd->blk_len) {
            break;
        }
        if (!sd->data_offset && !sd_start_write_block(sd)) {
            return length;
        }
        size_t count = MIN(length - done, sd->blk_len - sd->data_offset);
        memcpy(sd->data + sd->data_offset, data + done, count);
        done += count;
        sd->data_offset += count;
        if (sd->data_offset == sd->blk_len) {
            sd_finish_write_block(sd);
        }
    }
    return done;
}

static void sd_write_byte(SDState *sd, uint8_t value)
'''),
        ('hw/sd/sd.c',
         '''        if (sd->data_offset == 0) {
            /* Start of the block - let's check the address is valid */
            if (!address_in_range(sd, "WRITE_MULTIPLE_BLOCK",
                                  sd->data_start, sd->blk_len)) {
                break;
            }
            if (sd->size <= SDSC_MAX_CAPACITY) {
                if (sd_wp_addr(sd, sd->data_start)) {
                    sd->card_status |= WP_VIOLATION;
                    break;
                }
            }
        }
        sd->data[sd->data_offset++] = value;
        if (sd->data_offset >= sd->blk_len) {
            /* TODO: Check CRC before committing */
            sd->state = sd_programming_state;
            sd_blk_write(sd, sd->data_start, sd->data_offset);
            sd->blk_written++;
            sd->data_start += sd->blk_len;
            sd->data_offset = 0;
            sd->csd[14] |= 0x40;

            /* Bzzzzzzztt .... Operation complete.  */
            if (sd->multi_blk_cnt != 0) {
                if (--sd->multi_blk_cnt == 0) {
                    /* Stop! */
                    sd->state = sd_transfer_state;
                    break;
                }
            }

            sd->state = sd_receivingdata_state;
        }''',
         '''        if (!sd->data_offset && !sd_start_write_block(sd)) {
            break;
        }
        sd->data[sd->data_offset++] = value;
        if (sd->data_offset >= sd->blk_len) {
            sd_finish_write_block(sd);
        }'''),
        ('hw/sd/sd.c', '    sc->write_byte = sd_write_byte;',
         '''    sc->write_byte = sd_write_byte;
    sc->write_blocks = sd_emmc_write_blocks;'''),
    )
    for filename, before, after in edits:
        path = root / filename
        text = path.read_text()
        if after in text:
            continue
        if text.count(before) != 1:
            raise RuntimeError(f'eMMC bulk write hook mismatch: {filename}')
        path.write_text(text.replace(before, after, 1))
