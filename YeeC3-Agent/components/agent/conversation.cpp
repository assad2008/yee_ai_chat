#include "conversation.hpp"

namespace yee {
const char* label(Failure f) {
    static constexpr const char* names[]={"OK","WIFI OFFLINE","SYNC TIME","CHECK SERVER",
        "LINK LOST","BAD PROTOCOL","TIMEOUT","BUFFER FULL","AUDIO ERROR","UPLOAD LAG","SETUP NEEDED"};
    return names[static_cast<unsigned>(f)];
}
bool Conversation::active() const {
    const auto p=session.phase();
    return p!=Phase::Closed && p!=Phase::Idle && p!=Phase::Fault;
}
void Conversation::invalidate() {
    ++epoch_;
    mic.flush();
}
void Conversation::cancel() {
    pending_=recovering_=repeat_=false;
    interrupted_=active();
    session.stop();
    invalidate();
    mic.clear(ClearReason::Cancel);
    failure_=Failure::None;
}
void Conversation::press(uint32_t now) {
    const bool twice=pressed_ && now-last_press_<=350;
    last_press_=now;
    pressed_=!twice;
    const auto p=session.phase();
    const bool restart=p==Phase::Thinking || p==Phase::Recognize || p==Phase::Buffer ||
                       p==Phase::Play || p==Phase::Drain || p==Phase::Tail ||
                       p==Phase::Cancel;
    const bool start=!busy();
    if (!twice && session.cancel_capable() && active() && p!=Phase::Listen &&
        session.request_cancel(now)) {
        // Keep this WebSocket.  The local speaker is muted by toggle_voice;
        // the server confirms with turn.cancelled and then accepts a new turn.
        interrupted_=false;
        repeat_=false;
        pending_=false;
        recovering_=false;
        invalidate();
        return;
    }
    cancel();
    if (twice || (!start && !restart)) return;
    retries_=0;
    pending_=true;
    repeat_=restart;
    since_=now;
}
bool Conversation::begin(uint32_t now,bool online,bool clock_ready,bool greeting) {
    if (!pending_ || active()) return false;
    if (recovering_) {
        if (now-since_>=15000) {
            pending_=recovering_=false;
            failure_=online ? Failure::Lost : Failure::Offline;
            return false;
        }
        if (!online || now-since_<(retries_==0?1000u:4000u)) return false;
        ++retries_;
    }
    pending_=false;
    interrupted_=false;
    invalidate();
    mic.reset();
    timing_={};
    timing_.wait_ms=recovering_?0:now-since_;
    started_at_=upgraded_at_=now;
    waiting_mic_=true;
    session.start(now,greeting);
    failure_=Failure::None;
    if (!online || !clock_ready) {
        fail(!online?Failure::Offline:Failure::Clock,now);
        return false;
    }
    return true;
}
void Conversation::upgraded(uint32_t now,bool resume_attempted) {
    upgraded_at_=now;
    timing_.upgrade_ms=now-started_at_;
    timing_.resume_attempted=resume_attempted;
}
void Conversation::note_mic_ready(uint32_t now) {
    if (!waiting_mic_ || !mic_ready()) return;
    timing_.ready_ms=timing_.wait_ms+(now-started_at_);
    waiting_mic_=false;
}
void Conversation::fail(Failure reason,uint32_t now) {
    if (!active()) return;
    // Never retry authentication/upgrade failures, explicit stop or server commands.
    // A drop after the WebSocket upgrade is reported as Lost even while the
    // hello exchange is still in progress; that one is transient and may retry.
    const auto phase=session.phase();
    const bool established=phase!=Phase::Hello;
    session.stop(true);
    invalidate();
    failure_=reason;
    if ((reason==Failure::Lost || reason==Failure::Offline) &&
        (established || recovering_ || phase==Phase::Hello)) {
        if (!recovering_ && (retries_==0 || now-since_>=15000)) {
            since_=now;
            retries_=0;
        }
        if (retries_<2 && now-since_<15000) {
            recovering_=pending_=repeat_=true;
            return;
        }
    }
    recovering_=pending_=false;
}
uint32_t Conversation::retry_in(uint32_t now) const {
    if (!pending_ || !recovering_) return 0;
    // Same 1 s / 4 s schedule as begin(); the 15 s window is handled there.
    const uint32_t wait=retries_==0?1000u:4000u;
    const uint32_t elapsed=now-since_;
    return elapsed>=wait?0:wait-elapsed;
}
void Conversation::tick(uint32_t now) {
    if (!active()) return;
    if (recovering_ && now-since_>=15000) { fail(Failure::Timeout,now); return; }
    const auto before=session.phase();
    session.tick(now);
    if (!active()) {
        if (session.phase()==Phase::Fault) failure_=Failure::Timeout;
        invalidate();
    }
    // Playback just finished: the RX DMA has been clocking the speaker audio
    // the whole time. Discard that backlog before the next upload so the old
    // answer cannot be recognized as the user's first words.
    if (before!=Phase::Listen && session.listening()) {
        invalidate();
        if (before==Phase::Tail) mic.clear(ClearReason::PlaybackEnd);
        // Greeting timeout still uses the initial cold-start discard.
    }
}
void Conversation::receive(uint8_t op,const uint8_t* data,size_t n,bool end,uint32_t now) {
    if (!active()) return;
    const auto before=session.phase();
    const auto result=session.receive(op,data,n,end,now);
    if (result!=Result::Ok) {
        failure_=result==Result::Overflow?Failure::Overflow:Failure::Protocol;
        invalidate();
        return;
    }
    if (before==Phase::Hello && session.phase()!=Phase::Hello) {
        timing_.hello_ms=now-upgraded_at_;
        recovering_=false;
    }
    if (before!=Phase::Listen && session.listening() && before!=Phase::Hello) {
        // Every non-cold recovery, including turn.error/control.complete,
        // starts a fresh DMA boundary. Old reads cannot enter the new queue.
        invalidate();
        if (before==Phase::Cancel) {
            repeat_=interrupted_=recovering_=pending_=false;
            mic.clear(ClearReason::Cancel);
        } else if (before==Phase::Play || before==Phase::Drain || before==Phase::Tail ||
                   before==Phase::Buffer) {
            mic.clear(ClearReason::PlaybackEnd);
        } else {
            mic.clear(ClearReason::Other);
        }
    }
    if (before==Phase::Listen && !session.listening()) {
        repeat_=false;
        invalidate();
    } else if (!active()) invalidate();
}
} // namespace yee
