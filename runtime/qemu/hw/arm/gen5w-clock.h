/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef GEN5W_CLOCK_H
#define GEN5W_CLOCK_H
#include <stdbool.h>
#include <stdint.h>
/* Behavioral A53 tree. Shared PLL/ordinary bus boot state is measured on a
 * same-SoC sibling; remaining rules are OSS assumptions. */
enum { GEN5W_PERI_TCX = 0, GEN5W_PERI_TCT = 1, GEN5W_PERI_TCZ = 2 };
typedef struct Gen5WPLL {
    uint16_t p, m;
    uint8_t s;
    bool enabled, locked;
} Gen5WPLL;
typedef struct Gen5WClockNode {
    uint8_t source;
    uint32_t measured_hz; /* Captured rate only; source/divider unobserved. */
    uint32_t divisor, fraction; /* DCO numerator / 2^24, zero for divider */
    bool known, gate, powered, reset;
} Gen5WClockNode;
enum { GEN5W_IOBUS_BANKS = 5, GEN5W_CLOCK_CPUS = 4 };
typedef struct Gen5WIOBus {
    uint32_t pwdn[GEN5W_IOBUS_BANKS], reset[GEN5W_IOBUS_BANKS];
    uint64_t context_x0[GEN5W_CLOCK_CPUS];
} Gen5WIOBus;
typedef struct Gen5WClock {
    Gen5WIOBus iobus;
    Gen5WPLL pll[10]; /* PLL0..4, video0/1, CPU0, GPU, G2D */
    Gen5WClockNode bus[17], peri[114];
} Gen5WClock;
void gen5w_clock_reset(Gen5WClock *s);
/* Success-only SDK ABI shape for captured mobis_kk_v0.1.26 SIP_CLK_INIT:
 * a0 is both CKC_OK and major 0; a1/a2 are minor 1/patch 26. Only a0..a2
 * are written. This is not TF-A 1.1.0's a3-status contract, does not infer
 * failure replies, and deliberately performs no initialization side effects. */
bool gen5w_clock_init_reply_old_monitor(uint32_t fn, uint32_t result[3]);
/* False means unsupported: caller must retain the architectural SMC trap.
 * Never place a negative status in an unsigned rate result. Transactional. */
bool gen5w_clock_call(Gen5WClock *s, uint32_t fn, uint32_t id,
                      uint32_t enable, uint32_t hz, uint32_t *result);
/* Monitor clock-service saved x0 only; PSCI does not update this context. */
bool gen5w_clock_smc(Gen5WClock *s, unsigned cpu, uint32_t fn, uint32_t id,
                     uint64_t a2, uint32_t hz, uint64_t *result);
uint32_t gen5w_clock_output(const Gen5WClock *s, bool peripheral, unsigned id);
struct DeviceState;
void gen5w_iobus_state_bind(Gen5WIOBus *state);
void gen5w_timer_secure_clock(struct DeviceState *timer, uint32_t rate, bool reset);
uint32_t gen5w_r5_ccu_source_rate(struct DeviceState *ccu, unsigned source);
void gen5w_r5_ccu_bind_timer(struct DeviceState *ccu, struct DeviceState *timer);
struct ArchCPU;
void gen5w_timer_set_poll_cpu(struct DeviceState *timer, struct ArchCPU *cpu);
void gen5w_timer_set_ccu(struct DeviceState *timer, struct DeviceState *ccu);
void gen5w_timer_clock_before_change(struct DeviceState *timer);
void gen5w_timer_clock_after_change(struct DeviceState *timer);
void gen5w_timer_clock_restored(struct DeviceState *timer);
#endif
