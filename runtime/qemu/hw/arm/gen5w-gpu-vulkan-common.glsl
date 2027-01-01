#extension GL_GOOGLE_include_directive : require
#extension GL_EXT_shader_explicit_arithmetic_types_int64 : require
#extension GL_EXT_scalar_block_layout : require

const uint GPU_F_HADD = 1;
const uint GPU_F_HFMA = 2;
const uint GPU_F_FMA = 3;
const uint GPU_F_FADD = 4;
const uint GPU_F_FMAX = 5;
const uint GPU_F_FRCP = 6;
const uint GPU_F_CSEL = 7;
const uint GPU_F_MKVEC = 8;
const uint GPU_F_SHADDXL = 9;
const uint GPU_F_S16_TO_S32 = 10;
const uint GPU_F_VARYING = 11;
const uint GPU_F_SAMPLE = 12;
const uint GPU_F_FETCH = 13;
const uint GPU_F_PRELOAD = 14;
const uint GPU_F_POSITION = 15;
const uint GPU_F_ATEST = 16;
const uint GPU_F_EXPORT = 17;
const uint GPU_FRAGMENT_REGISTERS = 32;

uint clz32(uint x)
{
    return x == 0 ? 32 : uint(31 - findMSB(x));
}

uint clz64(uint64_t x)
{
    uint hi = uint(x >> 32);
    return hi != 0 ? clz32(hi) : 32 + clz32(uint(x));
}

uint texel(uint color, uint order, uint swizzle)
{
    if (order != 229) {
        if ((order & 4) != 0) {
            color = (color & 0xff00ff00u) | ((color & 255) << 16) | ((color >> 16) & 255);
        }
        if ((order & 16) != 0) {
            color |= 0xff000000u;
        }
    }
    if (swizzle == 0x688) {
        return color;
    }
    uint outv = 0;
    for (uint c = 0; c < 4; c++) {
        uint s = (swizzle >> (c * 3)) & 7;
        uint v = s < 4 ? (color >> (s * 8)) & 255 : s == 5 ? 255 : 0;
        outv |= v << (c * 8);
    }
    return outv;
}

uint half_to_float(uint h)
{
    h &= 65535;
    uint sign = (h & 0x8000) << 16, exp = (h >> 10) & 31, mant = h & 1023;
    if (exp == 31) { return sign | 0x7f800000u | (mant << 13); }
    if (exp != 0) { return sign | ((exp + 112) << 23) | (mant << 13); }
    if (mant == 0) { return sign; }
    uint shift = clz32(mant) - 21;
    return sign | ((113 - shift) << 23) | (((mant << shift) & 1023) << 13);
}

uint float_to_half(uint u)
{
    uint sign = (u >> 16) & 0x8000, exp = (u >> 23) & 255, mant = u & 0x7fffff;
    if (exp == 255) { return sign | 0x7c00 | (mant != 0 ? 0x200 : 0); }
    if (exp > 142) { return sign | 0x7c00; }
    if (exp < 102) { return sign; }
    uint value = exp < 113 ? mant | 0x800000 : mant;
    uint shift = exp < 113 ? 126 - exp : 13;
    uint roundv = (1u << (shift - 1)) - 1 + ((value >> shift) & 1);
    uint rounded = (value + roundv) >> shift;
    return sign | (exp < 113 ? rounded : ((exp - 112) << 10) + rounded);
}

float modifier(uint value, bool absolute, bool negative)
{
    return uintBitsToFloat((value & (absolute ? 0x7fffffffu : 0xffffffffu)) ^
                           (negative ? 0x80000000u : 0u));
}

float half_lane(uint value, uint swizzle, uint lane, bool absolute, bool negative)
{
    return modifier(half_to_float(value >> (16 * ((swizzle >> lane) & 1))), absolute, negative);
}

float float_result(float value, uint clamp_mode, uint bits)
{
    if ((clamp_mode == 1 || clamp_mode == 3) && value < 0) { value = 0; }
    if (clamp_mode == 2 && value < -1) { value = -1; }
    if (clamp_mode >= 2 && value > 1) { value = 1; }
    if ((bits & (1u << 25)) != 0 && isnan(value)) { value = 0; }
    if ((bits & (1u << 24)) != 0 && isinf(value)) {
        value = value < 0 ? -3.402823466e38 : 3.402823466e38;
    }
    return value;
}

bool finite2(vec2 v)
{
    return !isnan(v.x) && !isnan(v.y) && !isinf(v.x) && !isinf(v.y);
}

bool finite4(vec4 v)
{
    return finite2(v.xy) && finite2(v.zw);
}
