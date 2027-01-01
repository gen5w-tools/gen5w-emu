/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef GEN5W_MICOM_PROTOCOL_H
#define GEN5W_MICOM_PROTOCOL_H

#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#define GEN5W_MICOM_WELCOME_REQUEST_SIZE 10

typedef struct Gen5WMicomWelcomeParser {
    uint8_t data[GEN5W_MICOM_WELCOME_REQUEST_SIZE];
    uint32_t position;
} Gen5WMicomWelcomeParser;

static inline void gen5w_micom_welcome_parser_reset(Gen5WMicomWelcomeParser *p)
{
    p->position = 0;
}

/* Return true only for Android Welcome's 0x01fb option-info request. */
static inline bool gen5w_micom_welcome_parser_push(Gen5WMicomWelcomeParser *p,
                                                    uint8_t byte)
{
    static const uint8_t request[GEN5W_MICOM_WELCOME_REQUEST_SIZE] = {
        0xff, 0x8a, 0x01, 0x01, 0x01, 0xfb, 0x00, 0x02, 0x01, 0x8c,
    };
    uint32_t i;
    uint32_t next;
    uint8_t checksum = 0;
    bool match = true;

    if (!p->position && byte != 0xff) {
        return false;
    }
    p->data[p->position++] = byte;
    if (p->position < GEN5W_MICOM_WELCOME_REQUEST_SIZE) {
        return false;
    }

    for (i = 0; i < GEN5W_MICOM_WELCOME_REQUEST_SIZE; i++) {
        checksum ^= p->data[i];
        match &= p->data[i] == request[i];
    }

    /* Preserve a possible frame start inside a malformed candidate. */
    next = GEN5W_MICOM_WELCOME_REQUEST_SIZE;
    for (i = 1; i < GEN5W_MICOM_WELCOME_REQUEST_SIZE; i++) {
        if (p->data[i] == 0xff) {
            next = i;
            break;
        }
    }
    if (next < GEN5W_MICOM_WELCOME_REQUEST_SIZE) {
        for (i = next; i < GEN5W_MICOM_WELCOME_REQUEST_SIZE; i++) {
            p->data[i - next] = p->data[i];
        }
        p->position = GEN5W_MICOM_WELCOME_REQUEST_SIZE - next;
    } else {
        p->position = 0;
    }
    return match && checksum == 0;
}

#define GEN5W_MICOM_STARTUP_REQUEST_SIZE 9

/* Match Android's startup 0x0101 request with arbitrary fragmentation. */
static inline bool gen5w_micom_startup_parser_push(uint8_t *position,
                                                    uint8_t byte)
{
    static const uint8_t request[GEN5W_MICOM_STARTUP_REQUEST_SIZE] = {
        0xff, 0x8a, 0x01, 0x01, 0x01, 0x01, 0x00, 0x01, 0x74,
    };

    if (byte == request[*position]) {
        (*position)++;
    } else {
        *position = byte == 0xff;
    }
    if (*position == GEN5W_MICOM_STARTUP_REQUEST_SIZE) {
        *position = 0;
        return true;
    }
    return false;
}

#define GEN5W_MICOM_FRAME_MAX 264

typedef struct Gen5WMicomFrameParser {
    uint8_t data[GEN5W_MICOM_FRAME_MAX];
    uint32_t position;
    uint32_t expected;
} Gen5WMicomFrameParser;

static inline void gen5w_micom_frame_parser_reset(Gen5WMicomFrameParser *p)
{
    p->position = 0;
    p->expected = 0;
}

static inline uint8_t gen5w_micom_checksum(const uint8_t *data, size_t size)
{
    uint8_t checksum = 0;
    size_t i;

    for (i = 0; i < size; i++) {
        checksum ^= data[i];
    }
    return checksum;
}

/* Build FF|snd|rcv|type|funcH|funcL|len BE|payload|xor. Returns frame size. */
static inline size_t gen5w_micom_build_frame(uint8_t *out, size_t out_size,
                                             uint8_t snd, uint8_t rcv,
                                             uint8_t type, uint8_t func_h,
                                             uint8_t func_l, const uint8_t *payload,
                                             size_t payload_size)
{
    size_t total = payload_size + 9;

    if (total > out_size || payload_size + 1 > 0x101) {
        return 0;
    }
    out[0] = 0xff;
    out[1] = snd;
    out[2] = rcv;
    out[3] = type;
    out[4] = func_h;
    out[5] = func_l;
    out[6] = (uint8_t)((payload_size + 1) >> 8);
    out[7] = (uint8_t)(payload_size + 1);
    if (payload_size) {
        memcpy(out + 8, payload, payload_size);
    }
    out[total - 1] = gen5w_micom_checksum(out, total - 1);
    return total;
}

/* HEVService accepts frames only at receiver 0x88. */
static inline size_t gen5w_micom_build_hev_frame(uint8_t *out, size_t out_size,
                                                uint8_t func_h, uint8_t func_l,
                                                const uint8_t *payload,
                                                size_t payload_size)
{
    return gen5w_micom_build_frame(out, out_size, 0x0c, 0x88, 0x01, func_h,
                                  func_l, payload, payload_size);
}

static inline size_t gen5w_micom_build_ev_home_range_frame(uint8_t *out,
                                                          size_t out_size,
                                                          uint16_t range_km)
{
    /* VCU_DIST_EMPTY maps to HEV flag 0x26; the widget uses bits 8..23. */
    const uint8_t payload[] = { 0x2a, range_km >> 8, (uint8_t)range_km, 0 };

    return gen5w_micom_build_hev_frame(out, out_size, 0x8c, 0x02, payload,
                                     sizeof(payload));
}

/* Assemble one MICOM frame. Returns frame size, or 0 while incomplete. */
static inline size_t gen5w_micom_frame_parser_push(Gen5WMicomFrameParser *p,
                                                   uint8_t byte)
{
    uint16_t length;

    if (!p->position) {
        if (byte != 0xff) {
            return 0;
        }
        p->data[p->position++] = byte;
        return 0;
    }
    if (p->position >= GEN5W_MICOM_FRAME_MAX) {
        gen5w_micom_frame_parser_reset(p);
        return 0;
    }
    p->data[p->position++] = byte;
    if (p->position == 8) {
        length = ((uint16_t)p->data[6] << 8) | p->data[7];
        if (length < 1 || length > 0x101 || (size_t)length + 8 > GEN5W_MICOM_FRAME_MAX) {
            gen5w_micom_frame_parser_reset(p);
            if (byte == 0xff) {
                p->data[p->position++] = byte;
            }
            return 0;
        }
        p->expected = (uint32_t)length + 8;
    }
    if (p->expected && p->position == p->expected) {
        size_t size = p->position;
        bool valid = gen5w_micom_checksum(p->data, size - 1) == p->data[size - 1];

        p->position = 0;
        p->expected = 0;
        return valid ? size : 0;
    }
    return 0;
}

#endif
