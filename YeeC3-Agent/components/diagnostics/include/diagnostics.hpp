#pragma once
#include "probe.hpp"
#include "conversation.hpp"
namespace yee {
struct Diagnostics {
    Probe service;
    Stats audio;
    Phase phase=Phase::Idle;
    Failure error=Failure::None;
    uint32_t buffered=0, drops=0, peak=0, retries=0;
    uint32_t tail_ms=0, stale=0;
    bool ready=false, pending=false, repeat=false, maintenance=false;
    bool audio_open=false, audio_fault=false;
    uint32_t checked_ago=0;
};
// Caller owns the lock for the duration of this snapshot only.
Diagnostics inspect(const Conversation& call,const Probe& service,bool ready);
}
