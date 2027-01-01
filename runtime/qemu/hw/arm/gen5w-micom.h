/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef GEN5W_MICOM_H
#define GEN5W_MICOM_H
#include "chardev/char.h"
Chardev *gen5w_micom_uart(DeviceState *dev, Chardev *backend);
void gen5w_micom_watch_uart(DeviceState *dev, DeviceState *uart);
void gen5w_micom_start_welcome(DeviceState *dev, Error **errp);
void gen5w_micom_tap_nav(DeviceState *dev, Error **errp);
/* Vehicle setters require vehicle-peer=on and no external MICOM companion. */
void gen5w_micom_set_battery_soc(DeviceState *dev, uint8_t soc, Error **errp);
void gen5w_micom_set_range_km(DeviceState *dev, uint16_t range_km, Error **errp);
void gen5w_micom_set_ambient_c(DeviceState *dev, int8_t temp_c, Error **errp);
void gen5w_micom_set_driver_temp_c(DeviceState *dev, int8_t temp_c, Error **errp);
void gen5w_micom_set_passenger_temp_c(DeviceState *dev, int8_t temp_c, Error **errp);
uint8_t gen5w_micom_battery_soc(DeviceState *dev);
uint16_t gen5w_micom_range_km(DeviceState *dev);
int8_t gen5w_micom_ambient_c(DeviceState *dev);
int8_t gen5w_micom_driver_temp_c(DeviceState *dev);
int8_t gen5w_micom_passenger_temp_c(DeviceState *dev);
#endif
