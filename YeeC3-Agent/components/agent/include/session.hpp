#pragma once
#include "wire_format.hpp"
#include <string>

namespace yee {
enum class Phase { Idle, Hello, Greeting, Listen, Thinking, Buffer, Play, Drain, Tail, Cancel, Closed, Fault };
const char* name(Phase phase);
struct Stats {
    uint32_t received = 0, gaps = 0, underruns = 0, high_water = 0;
    uint32_t crc_errors = 0, turns = 0, first_audio_ms = 0, first_play_ms = 0;
    // Downlink frames discarded because a burst briefly exceeded the FIFO.
    uint32_t dropped = 0;
};
class Session {
public:
    // All calls serialized by the owner. No socket or codec I/O in this class.
    void start(uint32_t now, bool expect_greeting=false);
    void stop(bool fault=false);
    bool request_cancel(uint32_t now);
    bool cancel_pending() const { return cancel_pending_; }
    void cancel_sent() { cancel_pending_ = false; }
    bool cancel_capable() const { return cancel_v1_; }
    Result receive(uint8_t opcode, const uint8_t* data, size_t length, bool end, uint32_t now);
    bool playback(Pcm& block, uint32_t now);
    void tick(uint32_t now);
    Phase phase() const { return phase_; }
    bool listening() const { return phase_ == Phase::Listen; }
    const std::string& question() const { return question_; }
    const std::string& reply() const { return reply_; }
    bool show_weather() const { return weather_; }
    const Stats& stats() const { return stats_; }
    uint32_t played_ms() const { return played_ms_; }
    size_t buffered() const { return frames_.size(); }
    uint32_t tail_ms() const { return tail_ms_; }
    bool text_delta() const { return text_delta_v1_; }
private:
    Result control(uint32_t now);
    static bool accept(void*, const Pcm&, uint16_t);
    Phase phase_ = Phase::Idle;
    Frames<40> frames_;
    Decoder decoder_;
    Stats stats_{};
    std::array<char,4097> text_{};
    size_t used_ = 0;
    std::string question_,reply_;
    uint32_t last_ = 0, request_at_ = 0, played_ms_ = 0;
    uint32_t peak_ = 0, tail_ms_ = 120;
    bool timed_=false, waiting_audio_=false, waiting_play_=false;
    uint16_t prev_ = 0;
    uint8_t opcode_ = 0;
    bool weather_ = false, expect_greeting_ = false;
    bool turn_v1_ = false, text_delta_v1_ = false, cancel_v1_ = false;
    bool cancel_pending_ = false;
};
}  // namespace yee
