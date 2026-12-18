/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef GEN5W_FAST_EL3_H
#define GEN5W_FAST_EL3_H

#if defined(__APPLE__) && defined(__aarch64__) && \
    defined(CONFIG_TCG) && !defined(CONFIG_USER_ONLY)
#include "accel/tcg/tb-cpu-state.h"

#define GEN5W_FAST_EL3
bool gen5w_fast_el3_init(Error **errp);
void gen5w_fast_set_ram(void *base, size_t size);
bool gen5w_fast_el3_exec(CPUState *cs, const TCGTBCPUState *state);
#endif

#endif
