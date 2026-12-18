/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef HW_ARM_GEN5W_CAMERA_H
#define HW_ARM_GEN5W_CAMERA_H

typedef struct Gen5WCamera Gen5WCamera;

Gen5WCamera *gen5w_camera_new(const char *image, const char *device,
                              Error **errp);
void gen5w_camera_free(Gen5WCamera *camera);
bool gen5w_camera_dma(Gen5WCamera *camera, const uint32_t *wdma);

/* Called by AVFoundation's serial capture queue. */
#ifdef CONFIG_DARWIN
void gen5w_camera_submit_bgra(Gen5WCamera *camera, const uint8_t *data,
                              int width, int height, int stride);
void *gen5w_camera_macos_start(Gen5WCamera *camera, const char *device);
void gen5w_camera_macos_stop(void *capture);
#endif
#endif
