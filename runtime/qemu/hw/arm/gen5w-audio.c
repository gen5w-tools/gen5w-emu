/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * TCC803x audio DMA and SPDIF. Register layout and buffer programming follow
 * Telechips sound/soc/tcc/{tcc_audio_hw.h,tcc_adma.h,tcc_adma_pcm.c}.
 * PCM is paced by a virtual sample clock. The off-SoC path is a stereo sink.
 */
#include "qemu/osdep.h"
#include "audio/audio.h"
#include "hw/irq.h"
#include "hw/sysbus.h"
#include "migration/vmstate.h"
#include "qapi/error.h"
#include "qemu/bswap.h"
#include "qemu/error-report.h"
#include "qemu/timer.h"
#include "system/address-spaces.h"
#include "system/dma.h"
#include "system/runstate.h"
#include "gen5w-audio.h"

#define TYPE_GEN5W_AUDIO "gen5w-tcc803x-audio"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WAudio, GEN5W_AUDIO)

#define BANKS 7
#define MICROPHONE_I2S 3  /* Stock built-in mic is ALSA PCM 2, I2S_3. */
#define ADMA_SIZE 0x200
#define SPDIF_SIZE 0x1000
#define TRANSCTRL 0x38
#define CHCTRL 0x78
#define INTSTATUS 0x7c
#define RESET 0x180
#define SPDIF_TX_CONFIG 0x004
#define SPDIF_RX_CONFIG 0x804
#define TICKS_PER_SECOND 500
#define TICK_NS (NANOSECONDS_PER_SECOND / TICKS_PER_SECOND)
#define MAX_FRAMES (192000 / TICKS_PER_SECOND)
#define MIC_PREROLL_TICKS (TICKS_PER_SECOND / 50)
#define REG(words, offset) ((words)[(offset) / 4])

enum { DAI_TX, SPDIF_TX, DAI_RX, SPDIF_RX, CHANNELS };

static const struct {
    unsigned start, address_count, mono, reset_bit;
} channels[CHANNELS] = {
    [DAI_TX]   = { 0x40, 0x88, 0x68, 2 },
    [SPDIF_TX] = { 0x50, 0x90, 0,    4 },
    [DAI_RX]   = { 0x00, 0x8c, 0x28, 3 },
    [SPDIF_RX] = { 0x10, 0x94, 0,    5 },
};

typedef struct AudioBank {
    Gen5WAudio *audio;
    DeviceState *i2s;
    qemu_irq irq;
    MemoryRegion adma_mmio, spdif_mmio, drmr_mmio;
    uint32_t adma[ADMA_SIZE / 4], spdif[SPDIF_SIZE / 4];
    uint32_t position[CHANNELS];
    uint32_t drmr;
    uint8_t pending;
} AudioBank;

struct Gen5WAudio {
    SysBusDevice parent_obj;
    AudioBank bank[BANKS];
    DeviceState *chmux;
    QEMUTimer *timer;
    QEMUSoundCard card, mic_card;
    SWVoiceOut *voice;
    SWVoiceIn *mic;
    VMChangeStateEntry *mic_vm_handler;
    bool mic_requested;
    unsigned mic_preroll;
    unsigned rate, inputs;
    uint32_t frame_fraction;
    int64_t next_tick;
};

static void update_irq(AudioBank *bank)
{
    qemu_set_irq(bank->irq, (bank->pending & REG(bank->adma, CHCTRL)) != 0);
}

static bool running(AudioBank *bank, unsigned channel)
{
    uint32_t control = REG(bank->adma, CHCTRL);
    uint32_t reset = REG(bank->adma, RESET);

    if (!(control & BIT(28 + channel)) ||
        (reset & (BIT(channels[channel].reset_bit) |
                  BIT(channel >= DAI_RX)))) {
        return false;
    }
    switch (channel) {
    case DAI_TX:
    case DAI_RX:
        return bank->i2s && (gen5w_i2s_mode(bank->i2s) &
                             BIT(channel == DAI_TX ? 14 : 13)) &&
               !(bank->drmr & BIT(channel == DAI_TX ? 20 : 21));
    case SPDIF_TX:
        return REG(bank->spdif, SPDIF_TX_CONFIG) & 1;
    case SPDIF_RX:
        return (control & BIT(26)) && (REG(bank->spdif, SPDIF_RX_CONFIG) & 1);
    }
    return false;
}

static bool any_running(Gen5WAudio *s)
{
    for (unsigned i = 0; i < BANKS; i++) {
        for (unsigned ch = 0; ch < CHANNELS; ch++) {
            if (running(&s->bank[i], ch)) {
                return true;
            }
        }
    }
    return false;
}

static void audio_ready(void *opaque, int bytes)
{
    /* The virtual ADMA clock transfers PCM independently of host callbacks. */
}

static void update_microphone(Gen5WAudio *s, bool vm_running)
{
    bool enabled = s->mic_card.name && vm_running &&
        running(&s->bank[MICROPHONE_I2S], DAI_RX) &&
        gen5w_audio_port_connected(s->chmux, MICROPHONE_I2S, false);

    if (enabled == s->mic_requested) {
        return;
    }
    s->mic_requested = enabled;
    if (enabled) {
        struct audsettings settings = {
            .freq = s->rate, .nchannels = 2, .fmt = AUDIO_FORMAT_S16,
            .endianness = 0,
        };

        /* Some backends begin capture as soon as the input voice is opened. */
        s->mic = AUD_open_in(&s->mic_card, NULL, "Gen5W microphone", s,
                             audio_ready, &settings);
        if (!s->mic) {
            warn_report("Could not open Gen5W microphone audiodev");
        }
        s->mic_preroll = MIC_PREROLL_TICKS;
        AUD_set_active_in(s->mic, true);
    } else if (s->mic) {
        AUD_set_active_in(s->mic, false);
        AUD_close_in(&s->mic_card, s->mic);
        s->mic = NULL;
    }
}

static void microphone_vm_state(void *opaque, bool vm_running, RunState state)
{
    /* The next ADMA tick reopens the input on resume. */
    if (!vm_running) {
        update_microphone(opaque, false);
    }
}

void gen5w_audio_update(DeviceState *dev)
{
    Gen5WAudio *s = GEN5W_AUDIO(dev);

    update_microphone(s, runstate_is_running());
    if (any_running(s)) {
        if (!timer_pending(s->timer)) {
            s->frame_fraction = 0;
            s->next_tick = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + TICK_NS;
            timer_mod(s->timer, s->next_tick);
        }
    } else {
        timer_del(s->timer);
        if (s->voice) {
            AUD_set_active_out(s->voice, false);
        }
    }
}

static void transfer(AudioBank *bank, unsigned ch, unsigned frames,
                     int32_t mix[MAX_FRAMES][2], bool audible,
                     const uint8_t (*mic)[4])
{
    unsigned start = channels[ch].start;
    unsigned mono_reg = channels[ch].mono;
    uint32_t control = REG(bank->adma, CHCTRL);
    uint32_t trans = REG(bank->adma, TRANSCTRL);
    uint32_t count = REG(bank->adma, channels[ch].address_count);
    uint32_t parameter = REG(bank->adma, start + 4);
    unsigned word = parameter & 0xff;
    bool input = ch >= DAI_RX;
    bool mono = mono_reg && (control & BIT(16 + ch));
    unsigned sample_bytes = (control & BIT(12 + ch)) ? 2 : 4;
    unsigned samples = mono ? 1 : 2;
    unsigned frame_bytes, burst, length, period, pos;
    uint64_t base, length_bytes;
    uint8_t pcm[MAX_FRAMES * 8] = { 0 };

    /* 7.1 channel mode uses the extra ADMA addresses for separate lanes.
     * Advance the primary stereo lane used by this sink. */
    if (word != 1 && word != 2 && word != 4) {
        return;
    }
    burst = word << extract32(trans, 8 + ch * 2, 2);
    length_bytes = count & BIT(31) ?
        ((uint64_t)extract32(count, 0, 31) + 1) * word :
        ((uint64_t)(~parameter >> 8) + 1) * 16;
    period = (extract32(REG(bank->adma, start + 8), 0, 16) + 1) * burst;
    /* The driver doubles the mono RX ring in address-count mode. Its period
     * is programmed in bytes of the actual left-channel buffer. */
    if (mono && (ch != DAI_RX || (count & BIT(31)))) {
        length_bytes /= 2;
    }
    if (mono && ch == DAI_TX) {
        period /= 2;
    }
    base = REG(bank->adma, mono ? mono_reg : start);
    frame_bytes = sample_bytes * samples;
    /* Keep bus mastering on the board's low DRAM window. */
    if (base < 0x20000000 || base + length_bytes > 0xc0000000 ||
        length_bytes < frame_bytes || length_bytes % frame_bytes || !period) {
        return;
    }
    length = length_bytes;
    pos = bank->position[ch] % length;
    pos -= pos % frame_bytes;
    if (mic) {
        for (unsigned i = 0; i < frames; i++) {
            for (unsigned side = 0; side < samples; side++) {
                int16_t value = lduw_le_p(mic[i] + side * 2);
                uint8_t *p = pcm + i * frame_bytes + side * sample_bytes;

                if (sample_bytes == 2) {
                    stw_le_p(p, value);
                } else {
                    stl_le_p(p, value * 256);  /* S24_LE in a 32-bit word */
                }
            }
        }
    }
    for (unsigned done = 0; done < frames;) {
        unsigned chunk = MIN(frames - done, (length - pos) / frame_bytes);
        unsigned bytes = chunk * frame_bytes;

        if (input) {
            dma_memory_write(&address_space_memory, base + pos,
                             pcm + done * frame_bytes, bytes,
                             MEMTXATTRS_UNSPECIFIED);
        } else if (audible &&
                   dma_memory_read(&address_space_memory, base + pos, pcm,
                                   bytes, MEMTXATTRS_UNSPECIFIED) == MEMTX_OK) {
            for (unsigned i = 0; i < chunk; i++) {
                for (unsigned side = 0; side < 2; side++) {
                    const uint8_t *p = pcm + i * frame_bytes +
                                       (mono ? 0 : side * sample_bytes);
                    int16_t sample = sample_bytes == 2 ? lduw_le_p(p) :
                                     (int16_t)(ldl_le_p(p) >> 8);
                    mix[done + i][side] += sample;
                }
            }
        }

        if ((pos + bytes) / period != pos / period) {
            bank->pending |= BIT(ch);
        }
        pos += bytes;
        done += chunk;
        if (pos == length) {
            pos = 0;
            if (!(trans & BIT(16 + ch))) {
                REG(bank->adma, CHCTRL) &= ~BIT(28 + ch);
                break;
            }
        }
    }
    bank->position[ch] = pos;
    REG(bank->adma, start + 0xc) = REG(bank->adma, start) +
                                 pos * (mono ? 2 : 1);
    if (mono) {
        REG(bank->adma, mono_reg + 4) = base + pos;
    }
    if (mono && ch == DAI_TX) {
        burst = MAX(1, burst / 2);
    }
    REG(bank->adma, start + 8) = deposit32(REG(bank->adma, start + 8), 16, 16,
                                         pos % period / burst);
}

static void audio_tick(void *opaque)
{
    Gen5WAudio *s = opaque;
    int32_t mix[MAX_FRAMES][2] = {};
    uint8_t output[MAX_FRAMES][4];
    uint8_t mic[MAX_FRAMES][4] = {};
    unsigned scaled = s->frame_fraction + s->rate;
    unsigned frames = scaled / TICKS_PER_SECOND;
    bool audible = false;

    update_microphone(s, true);
    if (s->mic) {
        if (s->mic_preroll) {
            /* Let host PCM buffer briefly to absorb callback scheduling jitter. */
            s->mic_preroll--;
        } else {
            /* A short host read leaves the rest of this virtual tick silent. */
            AUD_read(s->mic, mic, frames * sizeof(mic[0]));
        }
    }
    s->frame_fraction = scaled % TICKS_PER_SECOND;
    for (unsigned i = 0; i < BANKS; i++) {
        AudioBank *bank = &s->bank[i];

        for (unsigned ch = 0; ch < CHANNELS; ch++) {
            if (running(bank, ch)) {
                bool connected = s->voice && ch < DAI_RX && (s->inputs & BIT(ch)) &&
                    gen5w_audio_port_connected(s->chmux, i, ch == SPDIF_TX);
                transfer(bank, ch, frames, mix, connected,
                         s->mic && i == MICROPHONE_I2S && ch == DAI_RX ?
                         mic : NULL);
                audible |= connected;
            }
        }
        update_irq(bank);
    }
    if (s->voice) {
        AUD_set_active_out(s->voice, audible);
        if (audible) {
            for (unsigned i = 0; i < frames; i++) {
                stw_le_p(output[i], CLAMP(mix[i][0], INT16_MIN, INT16_MAX));
                stw_le_p(output[i] + 2, CLAMP(mix[i][1], INT16_MIN, INT16_MAX));
            }
            /* Guest timing is independent of host audio backpressure. */
            AUD_write(s->voice, output, frames * sizeof(output[0]));
        }
    }
    update_microphone(s, true);
    if (any_running(s)) {
        int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
        if (s->next_tick < now - 5 * TICK_NS || s->next_tick > now) {
            s->next_tick = now;
        }
        s->next_tick += TICK_NS;
        timer_mod(s->timer, s->next_tick);
    }
}

static uint64_t adma_read(void *opaque, hwaddr offset, unsigned size)
{
    AudioBank *bank = opaque;

    if (offset == INTSTATUS) {
        return (bank->pending << 4) | (bank->pending & REG(bank->adma, CHCTRL));
    }
    return REG(bank->adma, offset);
}

static void clear_position(AudioBank *bank, unsigned ch)
{
    unsigned start = channels[ch].start;
    unsigned mono = channels[ch].mono;

    bank->position[ch] = 0;
    REG(bank->adma, start + 0xc) = REG(bank->adma, start);
    REG(bank->adma, start + 8) &= 0xffff;
    if (mono) {
        REG(bank->adma, mono + 4) = REG(bank->adma, mono);
    }
}

static void adma_write(void *opaque, hwaddr offset, uint64_t value,
                       unsigned size)
{
    AudioBank *bank = opaque;

    if (offset == INTSTATUS) {
        bank->pending &= ~(value | (value >> 4));
        update_irq(bank);
        return;
    }
    for (unsigned ch = 0; ch < CHANNELS; ch++) {
        unsigned start = channels[ch].start;
        unsigned mono = channels[ch].mono;

        if (offset == start + 0xc || (mono && offset == mono + 4)) {
            return;
        }
        if (offset == start + 8) {
            value &= 0xffff;
        }
    }
    REG(bank->adma, offset) = value;
    for (unsigned ch = 0; ch < CHANNELS; ch++) {
        if (offset == channels[ch].start ||
            (channels[ch].mono && offset == channels[ch].mono)) {
            clear_position(bank, ch);
        }
        if (offset == RESET &&
            (value & (BIT(channels[ch].reset_bit) | BIT(ch >= DAI_RX)))) {
            clear_position(bank, ch);
            bank->pending &= ~BIT(ch);
        }
    }
    if (offset == CHCTRL || offset == RESET) {
        update_irq(bank);
        gen5w_audio_update(DEVICE(bank->audio));
    }
}

static uint64_t spdif_read(void *opaque, hwaddr offset, unsigned size)
{
    AudioBank *bank = opaque;
    return REG(bank->spdif, offset);
}

static void spdif_write(void *opaque, hwaddr offset, uint64_t value,
                        unsigned size)
{
    AudioBank *bank = opaque;

    if (offset == 0x010 || offset == 0x810) {
        REG(bank->spdif, offset) &= ~value;
    } else {
        REG(bank->spdif, offset) = value;
    }
    if (offset == SPDIF_TX_CONFIG || offset == SPDIF_RX_CONFIG) {
        gen5w_audio_update(DEVICE(bank->audio));
    }
}

static uint64_t drmr_read(void *opaque, hwaddr offset, unsigned size)
{
    AudioBank *bank = opaque;

    return bank->drmr;
}

static void drmr_write(void *opaque, hwaddr offset, uint64_t value,
                       unsigned size)
{
    AudioBank *bank = opaque;

    /* Holding FIFO clear prevents the I2S block from requesting DMA. */
    bank->drmr = value;
    gen5w_audio_update(DEVICE(bank->audio));
}

static const MemoryRegionOps drmr_ops = {
    .read = drmr_read,
    .write = drmr_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static const MemoryRegionOps adma_ops = {
    .read = adma_read,
    .write = adma_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static const MemoryRegionOps spdif_ops = {
    .read = spdif_read,
    .write = spdif_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void audio_reset(DeviceState *dev)
{
    Gen5WAudio *s = GEN5W_AUDIO(dev);

    for (unsigned i = 0; i < BANKS; i++) {
        AudioBank *bank = &s->bank[i];

        memset(bank->adma, 0, sizeof(bank->adma));
        memset(bank->spdif, 0, sizeof(bank->spdif));
        memset(bank->position, 0, sizeof(bank->position));
        bank->pending = 0;
        bank->drmr = 0;
        update_irq(bank);
    }
    s->frame_fraction = 0;
    s->next_tick = 0;
    gen5w_audio_update(dev);
}

static int audio_post_load(void *opaque, int version)
{
    Gen5WAudio *s = opaque;

    update_microphone(s, false);
    if (s->frame_fraction >= TICKS_PER_SECOND) {
        return -EINVAL;
    }
    for (unsigned i = 0; i < BANKS; i++) {
        if (s->bank[i].pending & ~0xf) {
            return -EINVAL;
        }
        update_irq(&s->bank[i]);
    }
    return 0;
}

static const VMStateDescription bank_vmstate = {
    .name = "gen5w-audio-bank",
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(adma, AudioBank, ADMA_SIZE / 4),
        VMSTATE_UINT32_ARRAY(spdif, AudioBank, SPDIF_SIZE / 4),
        VMSTATE_UINT32_ARRAY(position, AudioBank, CHANNELS),
        VMSTATE_UINT8(pending, AudioBank),
        VMSTATE_UINT32(drmr, AudioBank),
        VMSTATE_END_OF_LIST()
    },
};

static const VMStateDescription audio_vmstate = {
    .name = TYPE_GEN5W_AUDIO,
    .version_id = 1,
    .minimum_version_id = 1,
    .post_load = audio_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_STRUCT_ARRAY(bank, Gen5WAudio, BANKS, 1, bank_vmstate, AudioBank),
        VMSTATE_TIMER_PTR(timer, Gen5WAudio),
        VMSTATE_UINT32(frame_fraction, Gen5WAudio),
        VMSTATE_INT64(next_tick, Gen5WAudio),
        VMSTATE_END_OF_LIST()
    },
};

static void audio_init(Object *obj)
{
    Gen5WAudio *s = GEN5W_AUDIO(obj);

    s->timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, audio_tick, s);
    for (unsigned i = 0; i < BANKS; i++) {
        AudioBank *bank = &s->bank[i];

        bank->audio = s;
        memory_region_init_io(&bank->adma_mmio, obj, &adma_ops, bank,
                              "gen5w.adma", ADMA_SIZE);
        sysbus_init_mmio(SYS_BUS_DEVICE(s), &bank->adma_mmio);
        if (i == 1 || i == 2) {
            memory_region_init_io(&bank->spdif_mmio, obj, &spdif_ops, bank,
                                  "gen5w.spdif", SPDIF_SIZE);
            sysbus_init_mmio(SYS_BUS_DEVICE(s), &bank->spdif_mmio);
        }
        if (i == 0 || i == 3) {
            memory_region_init_io(&bank->drmr_mmio, obj, &drmr_ops, bank,
                                  "gen5w.i2s-drmr", 4);
            sysbus_init_mmio(SYS_BUS_DEVICE(s), &bank->drmr_mmio);
        }
        sysbus_init_irq(SYS_BUS_DEVICE(s), &bank->irq);
    }
}

static void audio_unrealize(DeviceState *dev)
{
    Gen5WAudio *s = GEN5W_AUDIO(dev);

    timer_del(s->timer);
    update_microphone(s, false);
    if (s->mic_vm_handler) {
        qemu_del_vm_change_state_handler(s->mic_vm_handler);
        s->mic_vm_handler = NULL;
    }
    if (s->mic_card.name) {
        AUD_remove_card(&s->mic_card);
        s->mic_card.name = NULL;
    }
    if (s->voice) {
        AUD_close_out(&s->card, s->voice);
        s->voice = NULL;
    }
    if (s->card.name) {
        AUD_remove_card(&s->card);
        s->card.name = NULL;
    }
}

static void audio_finalize(Object *obj)
{
    timer_free(GEN5W_AUDIO(obj)->timer);
}

static void audio_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);

    device_class_set_legacy_reset(dc, audio_reset);
    dc->vmsd = &audio_vmstate;
    dc->unrealize = audio_unrealize;
    dc->user_creatable = false;
}

static const TypeInfo audio_type = {
    .name = TYPE_GEN5W_AUDIO,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WAudio),
    .instance_init = audio_init,
    .instance_finalize = audio_finalize,
    .class_init = audio_class_init,
};

static void audio_register(void)
{
    type_register_static(&audio_type);
}
type_init(audio_register)

DeviceState *gen5w_audio_create(DeviceState *gic, DeviceState *chmux,
                              const char *path, const char *audiodev,
                              const char *microphone, unsigned rate,
                              unsigned inputs)
{
    static const hwaddr bases[] = {
        0x16100000, 0x16700000, 0x16800000, 0x16200000,
        0x16a00000, 0x16b00000, 0x16c00000,
    };
    static const unsigned spi[] = { 80, 92, 94, 82, 100, 102, 104 };
    DeviceState *dev = qdev_new(TYPE_GEN5W_AUDIO);
    Gen5WAudio *s = GEN5W_AUDIO(dev);
    SysBusDevice *bus = SYS_BUS_DEVICE(dev);
    struct audsettings settings = {
        .freq = rate, .nchannels = 2, .fmt = AUDIO_FORMAT_S16,
        .endianness = 0,
    };

    s->chmux = chmux;
    s->rate = rate;
    s->inputs = inputs;
    if (audiodev) {
        s->card.state = audio_state_by_name(audiodev, &error_fatal);
        AUD_register_card(path, &s->card, &error_fatal);
        s->voice = AUD_open_out(&s->card, NULL, path, s, audio_ready,
                                &settings);
        if (!s->voice) {
            error_setg(&error_fatal, "Could not open Gen5W audio output");
        }
    }
    if (microphone) {
        s->mic_card.state = audio_state_by_name(microphone, &error_fatal);
        AUD_register_card("Gen5W microphone", &s->mic_card, &error_fatal);
        s->mic_vm_handler = qemu_add_vm_change_state_handler(microphone_vm_state,
                                                            s);
    }

    sysbus_realize_and_unref(bus, &error_fatal);
    gen5w_audio_chmux_bind_audio(chmux, dev);
    for (unsigned i = 0, mmio = 0; i < BANKS; i++) {
        sysbus_mmio_map(bus, mmio++, bases[i]);
        if (i == 1 || i == 2) {
            sysbus_mmio_map(bus, mmio++, bases[i] + 0x2000);
        }
        if (i == 0 || i == 3) {
            sysbus_mmio_map(bus, mmio++, bases[i] + 0x1050);
        }
        sysbus_connect_irq(bus, i, qdev_get_gpio_in(gic, spi[i]));
    }
    return dev;
}

void gen5w_audio_bind_i2s(DeviceState *audio, unsigned block, DeviceState *i2s)
{
    GEN5W_AUDIO(audio)->bank[block].i2s = i2s;
    gen5w_i2s_bind_audio(i2s, audio);
}
