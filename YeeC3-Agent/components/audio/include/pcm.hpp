#pragma once
#include <array>
#include <cstdint>
#include <cstddef>

namespace yee {
constexpr size_t kRate = 16000;
constexpr size_t kFrameMs = 20;
constexpr size_t kSamples = kRate * kFrameMs / 1000;
using Pcm = std::array<int16_t, kSamples>;
static_assert(sizeof(Pcm) == 640);

// One owner or external lock. No per-frame allocation.
template<size_t N>
class Frames {
    std::array<Pcm, N> data_{};
    size_t read_ = 0;
    size_t count_ = 0;
public:
    bool push(const Pcm& frame) {
        if (count_ == N) return false;
        data_[(read_ + count_) % N] = frame;
        ++count_;
        return true;
    }
    bool pop(Pcm& out) {
        if (!count_) return false;
        out = data_[read_];
        read_ = (read_ + 1) % N;
        --count_;
        return true;
    }
    // Keep the queue real-time under a producer burst. Dropping the oldest
    // unplayed block only loses one frame; refusing new audio would stall the
    // stream until the whole FIFO drained.
    bool drop_oldest() {
        if (!count_) return false;
        read_ = (read_ + 1) % N;
        --count_;
        return true;
    }
    size_t size() const { return count_; }
    void clear() { count_ = read_ = 0; }
};
}  // namespace yee
