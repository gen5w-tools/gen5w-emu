#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include "gen5w-micom-protocol.h"
#include "gen5w-micom-replies.h"

static const uint8_t request[] = {
    0xff, 0x8a, 0x01, 0x01, 0x01, 0xfb, 0x00, 0x02, 0x01, 0x8c,
};
static const uint8_t response[] = {
    0xff, 0x4d, 0xc3, 0x00, 0xcd, 0x01, 0x00, 0x02, 0x01, 0xbe,
};
static const uint8_t startup[] = {
    0xff, 0x8a, 0x01, 0x01, 0x01, 0x01, 0x00, 0x01, 0x74,
};

static unsigned feed_startup(uint8_t *position, const uint8_t *data,
                             unsigned length)
{
    unsigned matches = 0;
    unsigned i;

    for (i = 0; i < length; i++) {
        matches += gen5w_micom_startup_parser_push(position, data[i]);
    }
    return matches;
}

static unsigned feed(Gen5WMicomWelcomeParser *p, const uint8_t *data,
                     unsigned length)
{
    unsigned matches = 0;
    unsigned i;

    for (i = 0; i < length; i++) {
        matches += gen5w_micom_welcome_parser_push(p, data[i]);
    }
    return matches;
}

int main(void)
{
    Gen5WMicomWelcomeParser p = {{0}, 0};
    uint8_t changed[sizeof(request)];
    uint8_t stream[64];
    uint8_t startup_position = 0;
    uint8_t checksum = 0;
    unsigned i;
    unsigned length = 0;

    /* Every split point produces exactly one match, and only at the end. */
    for (i = 0; i < sizeof(request); i++) {
        gen5w_micom_welcome_parser_reset(&p);
        assert(feed(&p, request, i) == 0);
        assert(feed(&p, request + i, sizeof(request) - i) == 1);
        assert(p.position == 0);
    }

    /* Response, unrelated, and malformed traffic never causes a start. */
    assert(feed(&p, response, sizeof(response)) == 0);
    for (i = 0; i < sizeof(request); i++) {
        unsigned j;
        for (j = 0; j < sizeof(changed); j++) {
            changed[j] = request[j];
        }
        changed[i] ^= 0x80;
        assert(feed(&p, changed, sizeof(changed)) == 0);
    }

    /* A malformed candidate followed immediately by a valid frame resyncs. */
    stream[length++] = 0x42;
    for (i = 0; i < sizeof(request); i++) {
        stream[length++] = request[i];
    }
    stream[length - 1] ^= 1;
    for (i = 0; i < sizeof(request); i++) {
        stream[length++] = request[i];
    }
    for (i = 0; i < sizeof(request); i++) {
        stream[length++] = request[i];
    }
    assert(feed(&p, stream, length) == 2);

    /* Reset discards a partial candidate. */
    gen5w_micom_welcome_parser_reset(&p);
    assert(feed(&p, request, 5) == 0);
    gen5w_micom_welcome_parser_reset(&p);
    assert(feed(&p, request, sizeof(request)) == 1);

    /* The lightweight peer recognizes startup independently of Welcome. */
    for (i = 0; i < sizeof(startup); i++) {
        startup_position = 0;
        assert(feed_startup(&startup_position, startup, i) == 0);
        assert(feed_startup(&startup_position, startup + i,
                            sizeof(startup) - i) == 1);
        assert(startup_position == 0);
    }
    for (i = 0; i < sizeof(startup); i++) {
        changed[i] = startup[i];
    }
    changed[sizeof(startup) - 1] ^= 1;
    assert(feed_startup(&startup_position, changed, sizeof(startup)) == 0);
    assert(feed_startup(&startup_position, startup, sizeof(startup)) == 1);

    assert(sizeof(gen5w_micom_android_startup_reply) == 158);
    assert(gen5w_micom_android_startup_reply[4] == 0x81);
    assert(gen5w_micom_android_startup_reply[5] == 0x01);
    assert(gen5w_micom_android_startup_reply[6] == 0x00);
    assert(gen5w_micom_android_startup_reply[7] == 0x96);
    for (i = 0; i < sizeof(gen5w_micom_android_startup_reply); i++) {
        checksum ^= gen5w_micom_android_startup_reply[i];
    }
    assert(checksum == 0);
    return 0;
}
