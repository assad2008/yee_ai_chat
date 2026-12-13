#pragma once
#include "pcm.hpp"

namespace yee {
// The audio task and sender share this queue under the conversation lock.
class CaptureQueue {
public:
    void reset();
    void clear();
    bool capture(const Pcm& frame, uint32_t now);
    bool take(Pcm& frame, uint32_t now, uint32_t& timestamp);
    uint32_t drops() const { return drops_; }
    uint32_t peak() const { return peak_; }
    unsigned stale_frames() const { return stale_; }
private:
    static constexpr size_t capacity = 8;
    struct Slot { Pcm pcm; uint32_t time; };
    std::array<Slot,capacity> slots_{};
    size_t head_=0, size_=0;
    unsigned stale_=0, consecutive_=0;
    uint32_t drops_=0, peak_=0;
};
} // namespace yee
