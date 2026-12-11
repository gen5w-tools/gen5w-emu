/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef GEN5W_GPS_H
#define GEN5W_GPS_H

#include "qemu/osdep.h"
#include "chardev/char.h"
#include "hw/qdev-core.h"

DeviceState *gen5w_gps_create(double latitude, double longitude,
                              double altitude, double speed_kmh,
                              double course);
Chardev *gen5w_gps_uart(DeviceState *dev, Chardev *backend);
void gen5w_gps_watch_uart(DeviceState *dev, DeviceState *uart);

#endif
