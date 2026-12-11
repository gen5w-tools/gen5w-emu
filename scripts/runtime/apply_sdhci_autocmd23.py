"""Complete SDHCI v3 Auto CMD23 using the upstream card command handler.

Stock Linux selects ADMA and writes Argument2 at SYSAD, then transfer mode
0x2b/0x3b. QEMU 10.1 masks out bit 3 and never sends SET_BLOCK_COUNT,
leaving the card receiving/sending after the host's block count expires.
"""
from pathlib import Path


def apply(source):
    path = Path(source) / 'hw/sd/sdhci.c'
    text = path.read_text()
    marker = '/* Gen5W: SDHCI v3 automatic SET_BLOCK_COUNT. */'
    if marker in text:
        return
    before = '    trace_sdhci_send_command(request.cmd, request.arg);'
    after = '''    /* Gen5W: SDHCI v3 automatic SET_BLOCK_COUNT. */
    if (s->sd_spec_version >= 3 &&
        (s->trnmod & (SDHC_TRNS_ACMD12 | SDHC_TRNS_ACMD23)) ==
            SDHC_TRNS_ACMD23 &&
        (s->cmdreg & SDHC_CMD_DATA_PRESENT) &&
        (request.cmd == 18 || request.cmd == 25)) {
        SDRequest auto_req = { .cmd = 23, .arg = s->sdmasysad };
        uint8_t auto_response[4];
        size_t auto_len;

        trace_sdhci_send_command(auto_req.cmd, auto_req.arg);
        auto_len = sdbus_do_command(&s->sdbus, &auto_req,
                                   auto_response, sizeof(auto_response));
        if (auto_len != 4) {
            s->acmd12errsts = R_SDHC_ACMD12ERRSTS_TIMEOUT_ERR_MASK;
            if (s->errintstsen & SDHC_EIS_CMD12ERR) {
                s->errintsts |= SDHC_EIS_CMD12ERR;
                s->norintsts |= SDHC_NIS_ERR;
            }
            sdhci_update_irq(s);
            return;
        }
    }

    trace_sdhci_send_command(request.cmd, request.arg);'''
    mask_before = 'value & SDHC_TRNMOD_MASK'
    mask_after = ('value & (SDHC_TRNMOD_MASK |\n'
                  '            (s->sd_spec_version >= 3 ? SDHC_TRNS_ACMD23 : 0))')
    for old, new in [(before, after), (mask_before, mask_after)]:
        if text.count(old) != 1:
            raise RuntimeError(f'SDHCI Auto CMD23 hook mismatch: {old}')
        text = text.replace(old, new)
    path.write_text(text)
