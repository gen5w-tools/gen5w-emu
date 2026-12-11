/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef GEN5W_R5_OTP_H
#define GEN5W_R5_OTP_H

#include "hw/sysbus.h"

bool gen5w_r5_otp_read(DeviceState *dev, uint32_t offset, void *out, size_t len);

#endif
