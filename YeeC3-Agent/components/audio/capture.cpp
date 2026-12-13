#include "capture.hpp"
#include <algorithm>

namespace yee {
#ifndef YEE_STALE_FRAMES
#define YEE_STALE_FRAMES 4
#endif
void CaptureQueue::reset() {
    drops_=peak_=0;
    clear();
}
void CaptureQueue::clear() {
    head_=size_=consecutive_=0;
    // RX continues to clock during playback. Drain old DMA before uploading.
    stale_=YEE_STALE_FRAMES;
}
bool CaptureQueue::capture(const Pcm& frame, uint32_t now) {
    if (stale_) { --stale_; return true; }
    if (size_==capacity) {
        head_=(head_+1)%capacity;
        --size_;
        ++drops_;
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
        if (now-slot.time>=capacity*kFrameMs) { ++drops_; continue; }
        frame=slot.pcm;
        timestamp=slot.time;
        return true;
    }
    return false;
}
} // namespace yee
