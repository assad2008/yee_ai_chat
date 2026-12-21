#include "capture.hpp"
#include <algorithm>

namespace yee {
#ifndef YEE_STALE_FRAMES
#define YEE_STALE_FRAMES 4
#endif
#ifndef YEE_STALE_COLD_FRAMES
#define YEE_STALE_COLD_FRAMES YEE_STALE_FRAMES
#endif
#ifndef YEE_STALE_PLAY_FRAMES
#define YEE_STALE_PLAY_FRAMES YEE_STALE_FRAMES
#endif
#ifndef YEE_STALE_CANCEL_FRAMES
#define YEE_STALE_CANCEL_FRAMES 4
#endif
void CaptureQueue::reset() {
    peak_=0;
    dma_discard_=full_drop_=age_drop_=0;
    last_lag_ms_=max_lag_ms_=lag_sum_ms_=lag_count_=0;
    clears_.fill(0);
    clear(ClearReason::ColdStart);
}
void CaptureQueue::flush() {
    head_=size_=consecutive_=0;
}
void CaptureQueue::clear(ClearReason reason) {
    head_=size_=consecutive_=0;
    ++clears_[unsigned(reason)];
    // RX continues to clock during playback. Drain old DMA before uploading.
    // Four 20 ms frames absorb the DMA backlog, but they are read quickly and
    // must not be added to the 120/160 ms playback tail.
    switch (reason) {
        case ClearReason::ColdStart: stale_=YEE_STALE_COLD_FRAMES; break;
        case ClearReason::PlaybackEnd: stale_=YEE_STALE_PLAY_FRAMES; break;
        case ClearReason::Cancel: stale_=YEE_STALE_CANCEL_FRAMES; break;
        case ClearReason::Other: stale_=YEE_STALE_FRAMES; break;
    }
}
bool CaptureQueue::capture(const Pcm& frame, uint32_t now) {
    if (stale_) {
        --stale_;
        ++dma_discard_;
        return true;
    }
    if (size_==capacity) {
        head_=(head_+1)%capacity;
        --size_;
        ++full_drop_;
        if (++consecutive_>=5) return false;
    } else consecutive_=0;
    slots_[(head_+size_)%capacity]={frame,now};
    ++size_;
    peak_=std::max(peak_,uint32_t(size_));
    return true;
}
bool CaptureQueue::take(Pcm& frame, uint32_t now, uint32_t& timestamp) {
    while (size_) {
        const auto& slot=slots_[head_];
        head_=(head_+1)%capacity;
        --size_;
        const uint32_t lag=now-slot.time;
        if (lag>=capacity*kFrameMs) { ++age_drop_; continue; }
        frame=slot.pcm;
        timestamp=slot.time;
        last_lag_ms_=lag;
        if (lag>max_lag_ms_) max_lag_ms_=lag;
        lag_sum_ms_+=lag;
        ++lag_count_;
        return true;
    }
    return false;
}
} // namespace yee
