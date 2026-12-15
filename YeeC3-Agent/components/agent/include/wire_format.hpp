#pragma once
#include "pcm.hpp"

namespace yee {
inline constexpr char kHello[] =
    R"({"type":"hello","config":{"version":2,"capabilities":["turn_v1","text_delta_v1","cancel_v1","playback_report_v1","control_v1"],"audio":{"to_server":{"format":"pcm","sample_rate":16000,"channels":1,"frame_duration":20},"from_server":{"format":"pcm","sample_rate":16000,"channels":1,"frame_duration":20}},"control":{"features":["audio","display","status","scene_basic"],"muted":false,"revision":1,"scene":"normal"}}})";
// Host integration tests use the legacy hello to keep the old event order
// covered while the real firmware negotiates the new capabilities.
inline constexpr char kHelloLegacy[] =
    R"({"type":"hello","config":{"version":2,"audio":{"to_server":{"format":"pcm","sample_rate":16000,"channels":1,"frame_duration":20},"from_server":{"format":"pcm","sample_rate":16000,"channels":1,"frame_duration":20}}}})";
constexpr size_t kHeader = 16;
using Packet = std::array<uint8_t, kHeader + sizeof(Pcm)>;
uint8_t crc8(const uint8_t* data, size_t n);
void encode(Packet& out, const Pcm& pcm, uint16_t sequence, uint32_t ms);

enum class Result { Ok, BadFrame, BadCrc, Overflow, BadControl };
using Sink = bool (*)(void*, const Pcm&, uint16_t);
class Decoder {
    Packet packet_{};
    size_t used_ = 0;
    unsigned errors_ = 0;
public:
    void reset() { used_ = errors_ = 0; }
    // end indicates the end of a complete WS message, not one TCP read.
    Result feed(const uint8_t* data, size_t length, bool end, Sink sink, void* ctx);
    uint32_t crc_errors = 0;
};
}  // namespace yee
