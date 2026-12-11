/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef GEN5W_MICOM_PROTOCOL_H
#define GEN5W_MICOM_PROTOCOL_H

#include <stdbool.h>
#include <stdint.h>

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

#endif
