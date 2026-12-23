#pragma once
#include "probe.hpp"
#include "conversation.hpp"
namespace yee {
struct Diagnostics {
    Probe service;
    ConnectionTiming connection;
    uint32_t full_check_ms=0,full_connections=0;
    Stats audio;
    Phase phase=Phase::Idle;
    Failure error=Failure::None;
    uint32_t buffered=0, drops=0, peak=0, retries=0;
    uint32_t tail_ms=0, stale=0;
    // Capture loss split by cause and clear counters by scenario.
    uint32_t dma_discard=0, full_drop=0, age_drop=0;
    uint32_t clear_cold=0, clear_play=0, clear_cancel=0, clear_other=0;
    uint32_t lag_ms=0, lag_max_ms=0, lag_avg_ms=0;
    bool ready=false, pending=false, repeat=false, maintenance=false;
    bool audio_open=false, audio_fault=false;
    uint32_t checked_ago=0;
};
// Caller owns the lock for the duration of this snapshot only.
Diagnostics inspect(const Conversation& call,const Probe& service,bool ready);
}
