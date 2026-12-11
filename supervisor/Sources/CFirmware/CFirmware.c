#include "CFirmware.h"

#ifdef __APPLE__
#include <CommonCrypto/CommonDigest.h>
#else
#include <openssl/sha.h>
#endif

void gen5w_sha224(const void *bytes, size_t size, uint8_t digest[28])
{
#ifdef __APPLE__
    CC_SHA224(bytes, (CC_LONG)size, digest);
#else
    SHA224(bytes, size, digest);
#endif
}
