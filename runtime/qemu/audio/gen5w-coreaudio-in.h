/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Included by the CoreAudio backend in the pinned QEMU source. */
#include <AudioToolbox/AudioToolbox.h>
#include "qemu/fifo8.h"
#include "qemu/thread.h"

typedef struct CoreaudioVoiceIn {
    HWVoiceIn hw;
    AudioQueueRef queue;
    CFStringRef uid;
    QemuMutex lock;
    Fifo8 fifo;
} CoreaudioVoiceIn;

static int coreaudio_init_in(HWVoiceIn *hw, struct audsettings *as,
                             void *opaque)
{
    CoreaudioVoiceIn *core = (CoreaudioVoiceIn *)hw;
    Audiodev *dev = opaque;
    const char *uid = dev->u.coreaudio.in_device;
    AudioDeviceID device = kAudioObjectUnknown;
    AudioObjectPropertyAddress address = {
        kAudioHardwarePropertyDefaultInputDevice,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain,
    };
    UInt32 size = sizeof(device);
    Float64 rate;
    unsigned channels = 0;
    struct audsettings actual = *as;
    OSStatus status;

    if (uid) {
        core->uid = CFStringCreateWithCString(NULL, uid, kCFStringEncodingUTF8);
        if (!core->uid) {
            dolog("Invalid input device UID\n");
            return -1;
        }
        address.mSelector = kAudioHardwarePropertyTranslateUIDToDevice;
        status = AudioObjectGetPropertyData(kAudioObjectSystemObject, &address,
                                            sizeof(core->uid), &core->uid,
                                            &size, &device);
    } else {
        status = AudioObjectGetPropertyData(kAudioObjectSystemObject, &address,
                                            0, NULL, &size, &device);
    }
    if (status || device == kAudioObjectUnknown) {
        dolog("Could not find CoreAudio input device %s\n", uid ?: "(default)");
        goto fail;
    }

    address.mSelector = kAudioDevicePropertyNominalSampleRate;
    size = sizeof(rate);
    status = AudioObjectGetPropertyData(device, &address, 0, NULL, &size, &rate);
    if (status || !(rate >= 8000 && rate <= 768000)) {
        dolog("Could not determine CoreAudio input sample rate\n");
        goto fail;
    }

    address.mSelector = kAudioDevicePropertyStreamConfiguration;
    address.mScope = kAudioDevicePropertyScopeInput;
    status = AudioObjectGetPropertyDataSize(device, &address, 0, NULL, &size);
    if (!status && size >= offsetof(AudioBufferList, mBuffers)) {
        g_autofree AudioBufferList *streams = g_malloc(size);

        status = AudioObjectGetPropertyData(device, &address, 0, NULL, &size,
                                            streams);
        if (!status) {
            for (unsigned i = 0; i < streams->mNumberBuffers; i++) {
                channels += streams->mBuffers[i].mNumberChannels;
            }
        }
    }
    if (!channels) {
        dolog("Selected CoreAudio device has no input channels\n");
        goto fail;
    }

    /* Let QEMU convert from the device clock and duplicate mono if needed. */
    actual.freq = rate;
    actual.nchannels = MIN(channels, 2);
    actual.fmt = AUDIO_FORMAT_S16;
    actual.endianness = 0;
    audio_pcm_init_info(&hw->info, &actual);
    hw->samples = actual.freq / 25; /* 40 ms */
    qemu_mutex_init(&core->lock);
    fifo8_create(&core->fifo, hw->samples * hw->info.bytes_per_frame);
    return 0;

fail:
    if (core->uid) {
        CFRelease(core->uid);
        core->uid = NULL;
    }
    return -1;
}

static void coreaudio_input_callback(void *opaque, AudioQueueRef queue,
                                      AudioQueueBufferRef buffer,
                                      const AudioTimeStamp *time,
                                      UInt32 packets,
                                      const AudioStreamPacketDescription *desc)
{
    CoreaudioVoiceIn *core = opaque;
    unsigned frame_bytes = core->hw.info.bytes_per_frame;
    unsigned bytes = buffer->mAudioDataByteSize / frame_bytes * frame_bytes;
    unsigned count = MIN(bytes, core->fifo.capacity);
    const uint8_t *data = buffer->mAudioData;

    qemu_mutex_lock(&core->lock);
    if (count > fifo8_num_free(&core->fifo)) {
        fifo8_drop(&core->fifo, count - fifo8_num_free(&core->fifo));
    }
    if (count) {
        fifo8_push_all(&core->fifo, data + bytes - count, count);
    }
    qemu_mutex_unlock(&core->lock);
    AudioQueueEnqueueBuffer(queue, buffer, 0, NULL);
}

static size_t coreaudio_read_in(HWVoiceIn *hw, void *buf, size_t len)
{
    CoreaudioVoiceIn *core = (CoreaudioVoiceIn *)hw;
    size_t count;

    qemu_mutex_lock(&core->lock);
    count = MIN(len, fifo8_num_used(&core->fifo));
    if (count) {
        count = fifo8_pop_buf(&core->fifo, buf, count);
    }
    qemu_mutex_unlock(&core->lock);
    return count;
}

static void coreaudio_stop_in(CoreaudioVoiceIn *core)
{
    if (core->queue) {
        /* Synchronous disposal waits for callbacks before resetting the FIFO. */
        AudioQueueDispose(core->queue, true);
        core->queue = NULL;
    }
    fifo8_reset(&core->fifo);
    core->hw.pending_emul = 0;
}

static void coreaudio_enable_in(HWVoiceIn *hw, bool enable)
{
    CoreaudioVoiceIn *core = (CoreaudioVoiceIn *)hw;
    AudioStreamBasicDescription format = {
        .mSampleRate = hw->info.freq,
        .mFormatID = kAudioFormatLinearPCM,
        .mFormatFlags = kLinearPCMFormatFlagIsSignedInteger |
                        kLinearPCMFormatFlagIsPacked,
        .mBytesPerPacket = hw->info.bytes_per_frame,
        .mFramesPerPacket = 1,
        .mBytesPerFrame = hw->info.bytes_per_frame,
        .mChannelsPerFrame = hw->info.nchannels,
        .mBitsPerChannel = 16,
    };
    UInt32 bytes = (hw->info.freq / 100) * hw->info.bytes_per_frame;
    OSStatus status;

    if (!enable) {
        coreaudio_stop_in(core);
        return;
    }
    if (core->queue) {
        return;
    }

    status = AudioQueueNewInput(&format, coreaudio_input_callback, core,
                                NULL, NULL, 0, &core->queue);
    if (!status && core->uid) {
        status = AudioQueueSetProperty(core->queue, kAudioQueueProperty_CurrentDevice,
                                       &core->uid, sizeof(core->uid));
    }
    for (unsigned i = 0; !status && i < 3; i++) {
        AudioQueueBufferRef buffer;

        status = AudioQueueAllocateBuffer(core->queue, bytes, &buffer);
        if (!status) {
            status = AudioQueueEnqueueBuffer(core->queue, buffer, 0, NULL);
        }
    }
    if (!status) {
        status = AudioQueueStart(core->queue, NULL);
    }
    if (status) {
        dolog("Could not start CoreAudio microphone capture (%d)\n", (int)status);
        coreaudio_stop_in(core);
    }
}

static void coreaudio_fini_in(HWVoiceIn *hw)
{
    CoreaudioVoiceIn *core = (CoreaudioVoiceIn *)hw;

    coreaudio_stop_in(core);
    fifo8_destroy(&core->fifo);
    qemu_mutex_destroy(&core->lock);
    if (core->uid) {
        CFRelease(core->uid);
    }
}
