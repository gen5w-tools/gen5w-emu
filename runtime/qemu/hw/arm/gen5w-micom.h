/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef GEN5W_MICOM_H
#define GEN5W_MICOM_H
#include "chardev/char.h"
Chardev *gen5w_micom_uart(DeviceState *dev, Chardev *backend);
void gen5w_micom_watch_uart(DeviceState *dev, DeviceState *uart);
void gen5w_micom_start_welcome(DeviceState *dev, Error **errp);
#endif
