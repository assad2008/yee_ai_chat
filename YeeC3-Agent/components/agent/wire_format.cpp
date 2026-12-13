#include "wire_format.hpp"
#include <algorithm>
#include <cstring>

namespace yee {
static uint16_t le16(const uint8_t* p) {
    return uint16_t(p[0] | (uint16_t(p[1]) << 8));
}
static void put16(uint8_t* p, uint16_t v) {
    p[0] = uint8_t(v);
    p[1] = uint8_t(v >> 8);
}

// Linear basis of the exact table in AgentServer app/core/protocol.py.
static constexpr auto table() {
    constexpr uint8_t basis[] = {0xf7,0xb9,0x25,0x4a,0x94,0x7f,0xfe,0xab};
    std::array<uint8_t, 256> values{};
    for (unsigned i=0; i<256; ++i)
        for (unsigned b=0; b<8; ++b)
            if (i & (1u << b)) values[i] ^= basis[b];
    return values;
}
uint8_t crc8(const uint8_t* data, size_t n) {
    static constexpr auto values = table();
    uint8_t crc = 0xff;
    while (n--) crc = values[crc ^ *data++];
    return crc;
}

void encode(Packet& out, const Pcm& pcm, uint16_t seq, uint32_t ms) {
    auto* p = out.data();
    put16(p, 0xf0d5);
    put16(p+2, 1);
    put16(p+4, uint16_t(ms));
    put16(p+6, uint16_t(ms >> 16));
    put16(p+8, seq);
    put16(p+10, sizeof(Pcm));
    p[13] = p[14] = p[15] = 0;
    for (size_t i=0; i<pcm.size(); ++i)
        put16(p+kHeader+2*i, uint16_t(pcm[i]));
    p[12] = crc8(p+kHeader, sizeof(Pcm));
}

Result Decoder::feed(const uint8_t* data, size_t n, bool end, Sink sink, void* ctx) {
    auto* p = packet_.data();
    while (n) {
        const size_t limit = used_ < kHeader ? kHeader : packet_.size();
        const auto take = std::min(n, limit-used_);
        std::memcpy(p+used_, data, take);
        used_ += take;
        data += take;
        n -= take;
        if (used_ == kHeader && (le16(p)!=0xf0d5 || le16(p+10)!=sizeof(Pcm))) {
            reset();
            return Result::BadFrame;
        }
        if (used_ != packet_.size()) continue;
        used_ = 0;
        Pcm samples{};
        if ((le16(p+2)&1) && crc8(p+kHeader, sizeof(Pcm))!=p[12]) {
            ++crc_errors;
            if (++errors_ >= 3) return Result::BadCrc;
            // Preserve the 20 ms slot with silence on isolated CRC failures.
        } else {
            errors_ = 0;
            for (size_t i=0; i<samples.size(); ++i)
                samples[i] = int16_t(le16(p+kHeader+2*i));
        }
        if (!sink(ctx, samples, le16(p+8))) return Result::Overflow;
    }
    if (end && used_) {
        reset();
        return Result::BadFrame;
    }
    return Result::Ok;
}
}  // namespace yee
