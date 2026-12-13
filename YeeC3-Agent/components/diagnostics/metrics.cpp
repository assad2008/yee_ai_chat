#include "diagnostics.hpp"
namespace yee {
Diagnostics inspect(const Conversation& call,const Probe& service,bool ready) {
    Diagnostics d;
    d.service=service;
    d.audio=call.session.stats();
    d.phase=call.session.phase();
    d.error=call.failure();
    d.buffered=call.session.buffered();
    d.drops=call.mic.drops();
    d.peak=call.mic.peak();
    d.tail_ms=call.session.tail_ms();
    d.stale=call.mic.stale_frames();
    d.retries=call.retries();
    d.ready=ready;
    d.pending=call.pending();
    d.repeat=call.repeat();
    return d;
}
}
