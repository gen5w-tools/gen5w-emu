/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef HW_ARM_GEN5W_AUDIO_H
#define HW_ARM_GEN5W_AUDIO_H

#include "hw/qdev-core.h"

DeviceState *gen5w_audio_create(DeviceState *gic, DeviceState *chmux,
                               const char *path, const char *audiodev,
                               const char *microphone, unsigned rate,
                               unsigned inputs);
void gen5w_audio_chmux_bind_audio(DeviceState *chmux, DeviceState *audio);
void gen5w_audio_bind_i2s(DeviceState *audio, unsigned block, DeviceState *i2s);
void gen5w_audio_update(DeviceState *audio);
void gen5w_i2s_bind_audio(DeviceState *i2s, DeviceState *audio);
uint32_t gen5w_i2s_mode(DeviceState *i2s);
bool gen5w_audio_port_connected(DeviceState *chmux, unsigned block, bool spdif);

#endif
