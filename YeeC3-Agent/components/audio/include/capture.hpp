#pragma once
#include "pcm.hpp"

namespace yee {
// Why the capture queue was reset.  Keeping the reason separate makes a
// playback-end clear distinguishable from a cancel or a cold start when the
// first upload still looks late.
enum class ClearReason { ColdStart, PlaybackEnd, Cancel, Other };
// The audio task and sender share this queue under the conversation lock.
class CaptureQueue {
public:
    void reset();
    void clear(ClearReason reason=ClearReason::Other);
    // Drop already-queued frames without adding DMA discard frames.
    void flush();
    bool ready() const { return stale_==0; }
    bool capture(const Pcm& frame, uint32_t now);
    bool take(Pcm& frame, uint32_t now, uint32_t& timestamp);
    // Legacy total: frames lost from the queue itself. DMA skips after
    // playback are reported separately because they are expected cleanup.
    uint32_t drops() const { return full_drop_+age_drop_; }
    uint32_t peak() const { return peak_; }
    unsigned stale_frames() const { return stale_; }
    // Split counters: DMA skips after playback, queue-full eviction and frames
    // that were already older than the 160 ms window when taken.
    uint32_t dma_discard() const { return dma_discard_; }
    uint32_t full_drop() const { return full_drop_; }
    uint32_t age_drop() const { return age_drop_; }
    uint32_t clears(ClearReason reason) const { return clears_[unsigned(reason)]; }
    // Capture-to-send delay of the most recent frame and its worst case (ms).
    // A true P95 needs a histogram; the max plus the average is enough to tell
    // "one slow Wi-Fi write" from "the queue is permanently lagging".
    uint32_t last_lag_ms() const { return last_lag_ms_; }
    uint32_t max_lag_ms() const { return max_lag_ms_; }
    uint32_t average_lag_ms() const {
        return lag_count_ ? lag_sum_ms_/lag_count_ : 0;
    }
private:
    static constexpr size_t capacity = 8;
    struct Slot { Pcm pcm; uint32_t time; };
    std::array<Slot,capacity> slots_{};
    size_t head_=0, size_=0;
    unsigned stale_=0, consecutive_=0;
    uint32_t peak_=0;
    uint32_t dma_discard_=0, full_drop_=0, age_drop_=0;
    uint32_t last_lag_ms_=0, max_lag_ms_=0, lag_sum_ms_=0, lag_count_=0;
    std::array<uint32_t,4> clears_{};
};
} // namespace yee
