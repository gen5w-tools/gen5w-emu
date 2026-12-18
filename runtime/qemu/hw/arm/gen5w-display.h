/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef GEN5W_DISPLAY_H
#define GEN5W_DISPLAY_H

#include "hw/qdev-core.h"
#include "qemu/thread.h"

QemuMutex *gen5w_gpu_framebuffer_lock(DeviceState *gpu);
void gen5w_vioc_set_fast_writes(DeviceState *vioc, bool enabled);
void gen5w_vioc_set_framebuffer_lock(DeviceState *vioc, QemuMutex *lock);

void gen5w_vioc_set_camera(DeviceState *vioc, const char *image,
                            const char *device, Error **errp);

#endif
