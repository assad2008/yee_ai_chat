#pragma once
#include "capture.hpp"
#include "session.hpp"

namespace yee {
enum class Failure {
    None, Offline, Clock, Connect, Lost, Protocol, Timeout, Overflow, Codec, Lag, Setup
};
const char* label(Failure failure);

struct ConnectionTiming {
    uint32_t wait_ms=0,upgrade_ms=0,hello_ms=0,ready_ms=0;
    bool resume_attempted=false;
};

// Serialize with a single short lock. Only the network worker may call begin()
// and only after the previous client (including its callbacks) was destroyed.
class Conversation {
public:
    Session session;
    CaptureQueue mic;
    void press(uint32_t now);
    void cancel();
    bool begin(uint32_t now, bool online, bool clock_ready, bool greeting);
    void fail(Failure reason, uint32_t now);
    void tick(uint32_t now);
    void receive(uint8_t op,const uint8_t* data,size_t length,bool end,uint32_t now);
    bool active() const;
    bool mic_ready() const { return session.listening() && mic.ready(); }
    bool pending() const { return pending_; }
    bool busy() const { return pending_ || active(); }
    bool interrupted() const { return interrupted_; }
    bool repeat() const { return repeat_; }
    Failure failure() const { return failure_; }
    uint32_t epoch() const { return epoch_; }
    uint32_t retries() const { return retries_; }
    const ConnectionTiming& timing() const { return timing_; }
    void upgraded(uint32_t now,bool resume_attempted);
    void note_mic_ready(uint32_t now);
    // Milliseconds until this conversation may retry, or 0 when it can start
    // now. The network task sleeps until this deadline instead of spinning.
    uint32_t retry_in(uint32_t now) const;
private:
    void invalidate();
    bool pending_=false, interrupted_=false, repeat_=false;
    bool recovering_=false, pressed_=false;
    uint32_t epoch_=0, retries_=0, since_=0, last_press_=0;
    ConnectionTiming timing_{};
    uint32_t started_at_=0, upgraded_at_=0;
    bool waiting_mic_=false;
    Failure failure_=Failure::None;
};
} // namespace yee
