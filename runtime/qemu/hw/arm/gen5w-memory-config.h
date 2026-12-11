/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef GEN5W_MEMORY_CONFIG_H
#define GEN5W_MEMORY_CONFIG_H

#include "hw/qdev-core.h"
#include "system/memory.h"

/* Interpose the main TZC-400 on one A53 view of a DRAM alias. Other masters
 * retain their existing views; their security attribution is board-specific
 * and is not inferred by this helper. */
void gen5w_memory_config_filter_dram(DeviceState *dev, MemoryRegion *view,
                                     MemoryRegion *target, hwaddr base,
                                     unsigned index);

#endif
