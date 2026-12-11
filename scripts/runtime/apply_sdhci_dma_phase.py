"""Opt-in asynchronous SDHCI DMA phase for the stock early application loader.

Its command acknowledgment writes back all sampled status bits. Upstream
synchronous DMA can coalesce CMD_COMPLETE and TRANSFER_COMPLETE, losing the
latter before the subsequent data wait. Preserve a distinct data phase and
let the existing card/DMA implementation determine success or failure.
"""
from pathlib import Path


def apply(source):
    source = Path(source)
    path = source / 'hw/sd/sdhci.c'
    header = source / 'include/hw/sd/sdhci.h'
    text = path.read_text()
    declaration = header.read_text()
    marker = '/* Gen5W: asynchronous initial DMA phase. */'
    if marker in text:
        if 'bool gen5w_async_dma;' not in declaration:
            raise RuntimeError('incomplete asynchronous SDHCI patch')
        apply_boundary(source)
        return
    before = '''        s->data_count = 0;
        sdhci_data_transfer(s);
    }
}

static void sdhci_end_transfer'''
    after = '''        s->data_count = 0;
        /* Gen5W: asynchronous initial DMA phase. */
        if (s->gen5w_async_dma && (s->trnmod & SDHC_TRNS_DMA)) {
            s->prnsts |= SDHC_DATA_INHIBIT | SDHC_DAT_LINE_ACTIVE |
                         (s->trnmod & SDHC_TRNS_READ ? SDHC_DOING_READ : SDHC_DOING_WRITE);
            /* Synthetic 1 ms device latency, not measured silicon timing. */
            timer_mod(s->transfer_timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 1000000);
        } else {
            sdhci_data_transfer(s);
        }
    }
}

static void sdhci_end_transfer'''
    if text.count(before) != 1:
        raise RuntimeError('SDHCI command/data boundary changed')
    text = text.replace(before, after)
    before = '    if (timer_pending(s->transfer_timer)) {\n        sdhci_resume_pending_transfer(s);\n    }'
    if text.count(before) != 2:
        raise RuntimeError('SDHCI MMIO transfer-resume hooks changed')
    text = text.replace(before, '    if (timer_pending(s->transfer_timer) && !s->gen5w_async_dma) {\n        sdhci_resume_pending_transfer(s);\n    }')
    before = 'static const Property sdhci_sysbus_properties[] = {'
    if text.count(before) != 1 or declaration.count('    bool pending_insert_quirk;') != 1:
        raise RuntimeError('SDHCI property layout changed')
    text = text.replace(before, before + '\n    DEFINE_PROP_BOOL("gen5w-async-dma", SDHCIState, gen5w_async_dma, false),')
    declaration = declaration.replace('    bool pending_insert_quirk;', '    bool gen5w_async_dma;\n    bool pending_insert_quirk;')
    header.write_text(declaration)
    path.write_text(text)
    apply_boundary(source)


def apply_boundary(source):
    path = Path(source) / 'hw/sd/sdhci.c'
    text = path.read_text()
    marker = '/* Gen5W: pause SDMA at the requested buffer boundary. */'
    if marker in text:
        return
    before = """    if (s->blkcnt == 0) {
        sdhci_end_transfer(s);
    } else {
        sdhci_update_irq(s);
    }
}

/* single block SDMA transfer */"""
    after = """    if (s->blkcnt == 0) {
        sdhci_end_transfer(s);
    } else {
        /* Gen5W: pause SDMA at the requested buffer boundary. */
        if (s->gen5w_async_dma) {
            /* Retain DATA_INHIBIT, but allow the SYSAD write that resumes
             * the suspended DMA engine. Upstream gates it on DOING_*. */
            s->prnsts &= ~(SDHC_DOING_READ | SDHC_DOING_WRITE);
        }
        sdhci_update_irq(s);
    }
}

/* single block SDMA transfer */"""
    if text.count(before) != 1:
        raise RuntimeError('SDHCI SDMA boundary changed')
    path.write_text(text.replace(before, after))
