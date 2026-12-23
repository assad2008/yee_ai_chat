#include "diagnostics.hpp"
namespace yee {
Diagnostics inspect(const Conversation& call,const Probe& service,bool ready) {
    Diagnostics d;
    d.service=service;
    d.connection=call.timing();
    d.audio=call.session.stats();
    d.phase=call.session.phase();
    d.error=call.failure();
    d.buffered=call.session.buffered();
    d.drops=call.mic.drops();
    d.peak=call.mic.peak();
    d.tail_ms=call.session.tail_ms();
    d.stale=call.mic.stale_frames();
    d.dma_discard=call.mic.dma_discard();
    d.full_drop=call.mic.full_drop();
    d.age_drop=call.mic.age_drop();
    d.clear_cold=call.mic.clears(ClearReason::ColdStart);
    d.clear_play=call.mic.clears(ClearReason::PlaybackEnd);
    d.clear_cancel=call.mic.clears(ClearReason::Cancel);
    d.clear_other=call.mic.clears(ClearReason::Other);
    d.lag_ms=call.mic.last_lag_ms();
    d.lag_max_ms=call.mic.max_lag_ms();
    d.lag_avg_ms=call.mic.average_lag_ms();
    d.retries=call.retries();
    d.ready=ready;
    d.pending=call.pending();
    d.repeat=call.repeat();
    return d;
}
}
