#pragma once
#include "wire_format.hpp"
#include "control.hpp"
#include <string>

namespace yee {
enum class Phase { Idle, Hello, Greeting, Listen, Thinking, Recognize, Buffer, Play, Drain, Tail, Cancel, Closed, Fault };
const char* name(Phase phase);
struct Stats {
    uint32_t received = 0, gaps = 0, underruns = 0, high_water = 0;
    uint32_t crc_errors = 0, turns = 0, first_audio_ms = 0, first_play_ms = 0;
    // Downlink frames discarded because a burst briefly exceeded the FIFO.
    uint32_t dropped = 0;
    // Playback has no valid queued frame: total and worst continuous gap.
    uint32_t gap_ms = 0, max_gap_ms = 0;
    // Queue level just before playback restarted after an underrun.
    uint32_t resume_water = 0;
    // Time spent between finalizing and the next request_text.
    uint32_t recognize_ms = 0;
};
// Per-turn playback facts sent once after response.audio.done when the board
// negotiated playback_report_v1. Counters are this turn's deltas, not the
// connection total, so they can be compared with the server's own timeline.
struct PlaybackReport {
    uint32_t turn = 0, first_queue_ms = 0, first_play_ms = 0, done_ms = 0;
    uint32_t underruns = 0, gap_ms = 0, max_gap_ms = 0, drops = 0;
    uint32_t low_water = 0, resume_water = 0;
    bool has_first_play = false;
    bool request_origin = false;
};
struct HomeEvent {
    ControlAction action = ControlAction::None;
    ControlPage page = ControlPage::None;
    ControlScene scene = ControlScene::Normal;
    char city[24]{};
    char text[40]{};
    char updated[12]{};
    char lunar[48]{};
    int32_t temperature = 0;
    bool has_temperature = false;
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
    uint32_t turn_id() const { return turn_id_; }
    uint32_t idle_ms() const { return idle_ms_; }
    bool take_report(PlaybackReport& out);
    Result receive(uint8_t opcode, const uint8_t* data, size_t length, bool end, uint32_t now);
    bool playback(Pcm& block, uint32_t now);
    void tick(uint32_t now);
    Phase phase() const { return phase_; }
    bool listening() const { return phase_ == Phase::Listen; }
    bool recognizing() const { return phase_ == Phase::Recognize; }
    const std::string& question() const { return question_; }
    const std::string& reply() const { return reply_; }
    const std::string& notice() const { return notice_; }
    bool notice_error() const { return notice_error_; }
    bool show_weather() const { return weather_; }
    const Stats& stats() const { return stats_; }
    uint32_t played_ms() const { return played_ms_; }
    size_t buffered() const { return frames_.size(); }
    uint32_t tail_ms() const { return tail_ms_; }
    bool text_delta() const { return text_delta_v1_; }
    bool report_capable() const { return report_v1_; }
    bool control_capable() const { return control_v1_; }
    // Control commands parsed from agent.command wait here for the control
    // executor. Socket callbacks never perform hardware I/O.
    bool take_command(ControlCommand& out);
    // show_page / sleep scene committed by control.complete(next=home).
    bool take_home_event(HomeEvent& out);
private:
    Result control(uint32_t now);
    static bool accept(void*, const Pcm&, uint16_t);
    uint32_t turn_of(const void* root) const;
    void reset_turn_metrics();
    void start_timing(uint32_t now);
    Phase phase_ = Phase::Idle;
    Frames<40> frames_;
    Decoder decoder_;
    Stats stats_{};
    std::array<char,4097> text_{};
    size_t used_ = 0;
    std::string question_,reply_,notice_;
    uint32_t last_ = 0, request_at_ = 0, played_ms_ = 0;
    uint32_t peak_ = 0, tail_ms_ = 120;
    uint32_t turn_id_ = 0, last_ended_turn_ = 0, cancel_turn_ = 0, recognize_at_ = 0;
    uint32_t idle_ms_ = 35000, gap_start_ = 0, notice_at_ = 0, text_seq_ = 0;
    bool timed_=false, waiting_audio_=false, waiting_play_=false, first_play_valid_=false;
    bool timing_started_=false, request_seen_=false, reply_seen_=false;
    uint16_t prev_ = 0;
    uint8_t opcode_ = 0;
    bool weather_ = false, expect_greeting_ = false;
    bool turn_v1_ = false, text_delta_v1_ = false, cancel_v1_ = false;
    bool report_v1_ = false, control_v1_ = false, notice_error_ = false;
    bool cancel_pending_ = false;
    ControlCommand commands_[4]{};
    uint8_t cmd_head_ = 0, cmd_count_ = 0;
    char control_request_id_[49]{};
    uint32_t control_turn_id_ = 0;
    ControlAction control_action_ = ControlAction::None;
    ControlPage control_page_ = ControlPage::None;
    ControlScene control_scene_ = ControlScene::Normal;
    char control_city_[24]{};
    char control_text_[40]{};
    char control_updated_[12]{};
    char control_lunar_[48]{};
    int32_t control_temp_ = 0;
    bool control_has_temp_ = false;
    bool has_home_event_ = false;
    HomeEvent home_event_{};
    // A fragmented message was in flight when the user cancelled. Its
    // remaining continuation frames must be discarded until FIN, otherwise a
    // half subtitle followed by its tail reports BAD PROTOCOL.
    bool discard_ = false;
    bool turn_audio_ = false;
    PlaybackReport report_{};
    bool report_pending_ = false;
    uint32_t turn_underruns_ = 0, turn_gap_ = 0, turn_max_gap_ = 0, turn_drops_ = 0;
    uint32_t turn_low_water_ = 0, turn_resume_water_ = 0;
    bool turn_low_water_valid_ = false;
};
}  // namespace yee
