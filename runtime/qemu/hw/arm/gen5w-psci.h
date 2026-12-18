/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef GEN5W_PSCI_H
#define GEN5W_PSCI_H
#include "target/arm/cpu.h"
DeviceState *gen5w_psci_install(ARMCPU **cpus, unsigned count, bool clocks);
void gen5w_psci_bind_timer(DeviceState *dev, DeviceState *timer);
bool gen5w_poweroff_is_call(ARMCPU *cpu, int exception);
#endif
