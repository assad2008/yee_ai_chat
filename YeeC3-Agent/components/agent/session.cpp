#include "session.hpp"
#include "cJSON.h"
#include <algorithm>
#include <cstdio>
#include <cstring>
#include <memory>

namespace yee {
#ifndef YEE_TAIL_QUIET_MS
#define YEE_TAIL_QUIET_MS 120
#endif
#ifndef YEE_TAIL_LOUD_MS
#define YEE_TAIL_LOUD_MS 160
#endif
const char* name(Phase phase) {
    static const char* labels[] = {"READY","CONNECTING","GREETING","LISTENING","THINKING","RECOGNIZING",
                                   "BUFFERING","SPEAKING","DRAIN","TAIL","CANCEL","CLOSED","ERROR"};
    return labels[static_cast<unsigned>(phase)];
}

void Session::start(uint32_t now, bool expect_greeting) {
    expect_greeting_ = expect_greeting;
    stop();
    stats_ = {};
    played_ms_=0;
    decoder_.crc_errors=0;
    reset_turn_metrics();
    prev_ = 0;
    weather_ = false;
    question_.clear();
    reply_.clear();
    notice_.clear();
    notice_error_ = false;
    turn_v1_ = text_delta_v1_ = cancel_v1_ = report_v1_ = control_v1_ = false;
    cmd_head_ = cmd_count_ = 0;
    has_home_event_ = false;
    home_event_ = HomeEvent{};
    control_request_id_[0] = 0;
    control_turn_id_ = 0;
    control_action_ = ControlAction::None;
    control_page_ = ControlPage::None;
    control_scene_ = ControlScene::Normal;
    control_city_[0] = control_text_[0] = control_updated_[0] = control_lunar_[0] = 0;
    control_temp_ = 0;
    control_has_temp_ = false;
    cancel_pending_ = false;
    discard_ = false;
    turn_audio_ = false;
    report_pending_ = false;
    turn_underruns_ = turn_gap_ = turn_max_gap_ = turn_drops_ = 0;
    turn_low_water_ = turn_resume_water_ = 0;
    turn_low_water_valid_ = false;
    turn_id_ = last_ended_turn_ = cancel_turn_ = recognize_at_ = gap_start_ = 0;
    idle_ms_ = 35000;
    peak_ = 0;
    tail_ms_ = YEE_TAIL_QUIET_MS;
    phase_ = Phase::Hello;
    last_ = now;
}

void Session::reset_turn_metrics() {
    request_at_=played_ms_=recognize_at_=0;
    timed_=waiting_audio_=waiting_play_=first_play_valid_=timing_started_=false;
    request_seen_=reply_seen_=false;
    stats_.first_audio_ms=stats_.first_play_ms=stats_.recognize_ms=stats_.resume_water=0;
    peak_=gap_start_=text_seq_=0;
    turn_audio_=false;
    turn_underruns_=turn_gap_=turn_max_gap_=turn_drops_=0;
    turn_low_water_=turn_resume_water_=0;
    turn_low_water_valid_=false;
}
void Session::start_timing(uint32_t now) {
    request_at_=now;
    timed_=waiting_audio_=waiting_play_=timing_started_=true;
    first_play_valid_=false;
    stats_.first_audio_ms=stats_.first_play_ms=0;
}

void Session::stop(bool fault) {
    phase_ = fault ? Phase::Fault : Phase::Closed;
    decoder_.reset();
    frames_.clear();
    opcode_ = 0;
    used_ = 0;
    discard_ = false;
    cancel_pending_ = false;
    report_pending_ = false;
    cmd_head_ = cmd_count_ = 0;
}

bool Session::take_command(ControlCommand& out) {
    if (cmd_count_ == 0) return false;
    out = commands_[cmd_head_];
    cmd_head_ = uint8_t((cmd_head_ + 1) % 4);
    --cmd_count_;
    return true;
}

bool Session::take_home_event(HomeEvent& out) {
    if (!has_home_event_) return false;
    out = home_event_;
    has_home_event_ = false;
    return true;
}

bool Session::request_cancel(uint32_t now) {
    if (!cancel_v1_ || cancel_pending_) return false;
    if (phase_==Phase::Idle || phase_==Phase::Hello || phase_==Phase::Greeting ||
        phase_==Phase::Listen || phase_==Phase::Cancel ||
        phase_==Phase::Closed || phase_==Phase::Fault) return false;
    // A long subtitle/control message may be half-parsed. Its continuation
    // frames belong to that old message; discard until FIN instead of letting
    // an opcode-0 continuation look like a bad protocol message.
    discard_ = opcode_ != 0 || used_ != 0;
    decoder_.reset();
    frames_.clear();
    opcode_ = 0;
    used_ = 0;
    played_ms_ = 0;
    timed_ = waiting_audio_ = waiting_play_ = false;
    question_.clear();
    reply_.clear();
    peak_ = 0;
    turn_audio_ = false;
    cmd_head_ = cmd_count_ = 0;
    cancel_turn_ = turn_id_;
    cancel_pending_ = true;
    phase_ = Phase::Cancel;
    last_ = now;
    return true;
}

static const char* field(const cJSON* root, const char* key) {
    return cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(root,key));
}

uint32_t Session::turn_of(const void* raw) const {
    const auto* root=static_cast<const cJSON*>(raw);
    auto* item=cJSON_GetObjectItemCaseSensitive(root,"turn_id");
    if (!cJSON_IsNumber(item) || item->valuedouble<=0) return 0;
    return uint32_t(item->valuedouble);
}

Result Session::control(uint32_t now) {
    text_[used_] = 0;
    const char* end = nullptr;
    std::unique_ptr<cJSON,decltype(&cJSON_Delete)> root(
        cJSON_ParseWithLengthOpts(text_.data(),used_+1,&end,true),cJSON_Delete);
    if (!root || end != text_.data()+used_ || !cJSON_IsObject(root.get())) return Result::BadControl;
    const char* type = field(root.get(),"type");
    if (!type) return Result::BadControl;
    const auto id=turn_of(root.get());
    if (phase_==Phase::Cancel && std::strcmp(type,"turn.cancelled") &&
        std::strcmp(type,"turn.error")) {
        // Old audio/subtitle events in flight must not fault the cancel path.
        last_ = now;
        return Result::Ok;
    }
    if (phase_==Phase::Hello) {
        auto* code = cJSON_GetObjectItemCaseSensitive(root.get(),"code");
        if (std::strcmp(type,"hello_response") || !cJSON_IsNumber(code) || code->valuedouble!=200)
            return Result::BadControl;
        auto* caps = cJSON_GetObjectItemCaseSensitive(root.get(),"capabilities");
        if (cJSON_IsArray(caps)) {
            cJSON* item = nullptr;
            cJSON_ArrayForEach(item, caps) {
                const char* capability = cJSON_GetStringValue(item);
                if (!capability) continue;
                if (!std::strcmp(capability,"turn_v1")) turn_v1_ = true;
                else if (!std::strcmp(capability,"text_delta_v1")) text_delta_v1_ = true;
                else if (!std::strcmp(capability,"cancel_v1")) cancel_v1_ = true;
                else if (!std::strcmp(capability,"playback_report_v1")) report_v1_ = true;
                else if (!std::strcmp(capability,"control_v1")) control_v1_ = true;
            }
        }
        // The server owns the idle policy. 0 keeps the local 35 s fallback;
        // positive values are honoured down to 1 s and capped at 600 s.
        auto* idle = cJSON_GetObjectItemCaseSensitive(root.get(),"idle_timeout_s");
        if (cJSON_IsNumber(idle) && idle->valuedouble>0) {
            const auto seconds=idle->valuedouble>600?600:idle->valuedouble;
            idle_ms_ = seconds<1 ? 1000u : uint32_t(seconds*1000);
        }
        bool greeting = expect_greeting_;
        auto* send_greeting = cJSON_GetObjectItemCaseSensitive(root.get(),"send_greeting");
        if (cJSON_IsBool(send_greeting)) greeting = cJSON_IsTrue(send_greeting);
        phase_ = greeting ? Phase::Greeting : Phase::Listen;
    } else if (!std::strcmp(type,"request_text") || !std::strcmp(type,"reply_text")) {
        if (id && turn_id_ && id<turn_id_) return Result::Ok; // late old turn
        if (id && last_ended_turn_ && id<=last_ended_turn_) return Result::Ok;
        const bool request=!std::strcmp(type,"request_text");
        if (id && id==turn_id_ && (request ? (request_seen_ || reply_seen_ || text_seq_) : reply_seen_))
            return Result::Ok; // idempotent repeat, even during Drain/Tail
        const char* line = field(root.get(),"text");
        if (!line || phase_==Phase::Play || phase_==Phase::Drain || phase_==Phase::Tail ||
            frames_.size()!=0) return Result::BadControl;
        if ((id && id!=turn_id_) || phase_==Phase::Listen || phase_==Phase::Greeting) {
            reset_turn_metrics();
            question_.clear();
            reply_.clear();
        }
        if (id) turn_id_ = id;
        if (request) {
            if (recognize_at_) {
                stats_.recognize_ms = now-recognize_at_;
                recognize_at_ = 0;
            }
            request_seen_=true;
            question_ = line;
            start_timing(now);
            reply_.clear();
            notice_.clear();
            phase_ = Phase::Thinking;
        } else {
            // Greeting and ASR fallback may have no request_text. Use this
            // reply's own arrival as a timing origin, never the previous turn.
            if (!timing_started_) start_timing(now);
            reply_seen_=true;
            const size_t length = std::strlen(line);
            reply_.assign(line, length < 4096 ? length : 4096);
            played_ms_=0;
            phase_ = Phase::Buffer;
        }
    } else if (!std::strcmp(type,"response.text.delta")) {
        // A late delta from the previous turn must not overwrite the new one,
        // and a retried/duplicated seq must not be appended twice.
        if (id && turn_id_ && id!=turn_id_) return Result::Ok;
        if (id && last_ended_turn_ && id<=last_ended_turn_) return Result::Ok;
        auto* seq_item=cJSON_GetObjectItemCaseSensitive(root.get(),"seq");
        if (cJSON_IsNumber(seq_item)) {
            const auto seq=uint32_t(seq_item->valuedouble);
            if (seq && text_seq_ && seq<=text_seq_) return Result::Ok;
            if (seq) text_seq_=seq;
        }
        const char* line = field(root.get(),"text");
        if (!line || phase_==Phase::Hello || phase_==Phase::Idle ||
            phase_==Phase::Closed || phase_==Phase::Fault) return Result::BadControl;
        if (phase_==Phase::Thinking || phase_==Phase::Listen) {
            reply_.clear();
            played_ms_=0;
            phase_ = Phase::Buffer;
        }
        if (reply_.size() < 4096) {
            const size_t room = 4096 - reply_.size();
            const size_t length = std::strlen(line);
            reply_.append(line, length < room ? length : room);
        }
    } else if (!std::strcmp(type,"turn.state")) {
        // State hints are advisory. They never reopen the microphone and a
        // late "thinking" must not push playback back to the thinking screen.
        const char* state = field(root.get(),"state");
        if (!state) return Result::BadControl;
        if (!std::strcmp(state,"finalizing")) {
            // Never let a late or duplicate finalizing rewind or re-enter Recognize.
            if (id && turn_id_ && id<=turn_id_) return Result::Ok;
            if (id && last_ended_turn_ && id<=last_ended_turn_) return Result::Ok;
            if (!id && !question_.empty()) return Result::Ok;
            if (phase_==Phase::Listen || phase_==Phase::Thinking) {
                if (id) turn_id_ = id;
                question_.clear();
                reply_.clear();
                reset_turn_metrics();
                recognize_at_ = now;
                phase_ = Phase::Recognize;
            }
        } else if (!std::strcmp(state,"thinking") || !std::strcmp(state,"tool")) {
            if (id && turn_id_ && id!=turn_id_) return Result::Ok;
            if (id && last_ended_turn_ && id<=last_ended_turn_) return Result::Ok;
            if (phase_==Phase::Recognize) phase_ = Phase::Thinking;
        } else if (!std::strcmp(state,"speaking")) {
            if (id && turn_id_ && id!=turn_id_) return Result::Ok;
            if (id && last_ended_turn_ && id<=last_ended_turn_) return Result::Ok;
        } else {
            // speech_started is an unconfirmed candidate. listening is only
            // advisory; neither may extend the device's user-idle timer.
            return Result::Ok;
        }
    } else if (!std::strcmp(type,"response.text.done") ||
               !std::strcmp(type,"turn.done")) {
        // Subtitle completion and a normal terminal event do not change
        // playback; the binary stream and response.audio.done are the
        // authoritative audio boundary.
        if (id && turn_id_ && id!=turn_id_) return Result::Ok;
        if (id && last_ended_turn_ && id<=last_ended_turn_) return Result::Ok;
    } else if (!std::strcmp(type,"turn.error")) {
        if (id && turn_id_ && id!=turn_id_ && id!=cancel_turn_) return Result::Ok;
        if (id && last_ended_turn_ && id<=last_ended_turn_) return Result::Ok;
        const uint32_t ended = id ? id : turn_id_;
        if (ended > last_ended_turn_) last_ended_turn_ = ended;
        frames_.clear();
        decoder_.reset();
        played_ms_=0;
        timed_=waiting_audio_=waiting_play_=first_play_valid_=false;
        cancel_pending_=false;
        cancel_turn_=0;
        peak_=0;
        turn_audio_=false;
        report_pending_=false;
        turn_low_water_ = turn_resume_water_ = 0;
        turn_low_water_valid_ = false;
        cmd_head_=cmd_count_=0;
        question_.clear();
        reply_.clear();
        notice_ = field(root.get(),"message") ? field(root.get(),"message") : "";
        if (notice_.size()>64) notice_.resize(64);
        notice_error_ = true;
        notice_at_ = now;
        phase_ = Phase::Listen;
    } else if (!std::strcmp(type,"turn.cancelled")) {
        if (id && (turn_id_ || cancel_turn_)) {
            const bool current = turn_id_ && id==turn_id_;
            const bool pending = cancel_turn_ && id==cancel_turn_;
            // An idempotent repeat for the just-cancelled turn is accepted so
            // the board can leave Cancel even after cancel_turn_ was cleared.
            if (!current && !pending) return Result::Ok;
        }
        if (id && phase_!=Phase::Cancel && last_ended_turn_ && id<=last_ended_turn_)
            return Result::Ok;
        const uint32_t ended = id ? id : (cancel_turn_ ? cancel_turn_ : turn_id_);
        if (ended > last_ended_turn_) last_ended_turn_ = ended;
        frames_.clear();
        decoder_.reset();
        played_ms_=0;
        timed_=waiting_audio_=waiting_play_=first_play_valid_=false;
        cancel_pending_=false;
        cancel_turn_=0;
        peak_=0;
        turn_audio_=false;
        report_pending_=false;
        turn_low_water_ = turn_resume_water_ = 0;
        turn_low_water_valid_ = false;
        cmd_head_=cmd_count_=0;
        question_.clear();
        reply_.clear();
        phase_ = Phase::Listen;
    } else if (!std::strcmp(type,"response.audio.done")) {
        if (id && turn_id_ && id!=turn_id_) return Result::Ok;
        if (id && last_ended_turn_ && id<=last_ended_turn_) return Result::Ok;
        if (phase_==Phase::Drain || phase_==Phase::Tail) return Result::Ok;
        if (phase_!=Phase::Play && phase_!=Phase::Buffer) {
            // Legacy unnumbered duplicate after playback also stays harmless.
            if (phase_==Phase::Listen && !id) return Result::Ok;
            return Result::BadControl;
        }
        if (timed_) ++stats_.turns;
        timed_=false;
        // Use only this turn's peak; a previous loud answer no longer decides
        // the tail of a quiet one.
        tail_ms_ = peak_ >= 6000 ? YEE_TAIL_LOUD_MS : YEE_TAIL_QUIET_MS;
        peak_ = 0;
        turn_audio_ = false;
        if (gap_start_) {
            const uint32_t gap=now-gap_start_>=kFrameMs?now-gap_start_:kFrameMs;
            stats_.gap_ms+=gap;
            turn_gap_+=gap;
            stats_.max_gap_ms=std::max(stats_.max_gap_ms,gap);
            turn_max_gap_=std::max(turn_max_gap_,gap);
            gap_start_=0;
        }
        // Enter Drain first; snapshot the report when Drain reaches Tail so
        // first_play_ms and low_water reflect actual frame consumption.
        phase_ = Phase::Drain;
    } else if (!std::strcmp(type,"control.complete")) {
        if (!control_v1_) return Result::Ok; // old firmware ignores unknown events
        if (!field(root.get(),"next") || !id) return Result::BadControl;
        const char* next = field(root.get(),"next");
        if (std::strcmp(next,"listen") && std::strcmp(next,"home")) return Result::BadControl;
        if (phase_!=Phase::Thinking && phase_!=Phase::Buffer) {
            // An idempotent repeat after the turn already returned to Listen
            // must not fault the connection; stale events for old turns are
            // ignored the same way.
            return Result::Ok;
        }
        if (id && turn_id_ && id!=turn_id_) return Result::Ok;
        const char* rid = field(root.get(),"request_id");
        if (rid && control_request_id_[0] && std::strcmp(rid,control_request_id_))
            return Result::Ok;
        if (frames_.size()!=0 || phase_==Phase::Cancel) return Result::Ok;
        const char* line = field(root.get(),"notice");
        notice_.clear();
        if (line) {
            const size_t full = std::strlen(line);
            const size_t cut = full < 60 ? full : 60;
            notice_.assign(line, cut);
            if (cut < full) {
                // Do not split a UTF-8 sequence at the byte limit. Remove the
                // incomplete trailing sequence (continuation bytes + lead).
                while (!notice_.empty() &&
                       (static_cast<uint8_t>(notice_.back()) & 0xC0) == 0x80)
                    notice_.pop_back();
                if (!notice_.empty() && static_cast<uint8_t>(notice_.back()) >= 0xC0)
                    notice_.pop_back();
            }
        }
        notice_at_ = now;
        notice_error_ = false;
        timed_ = waiting_audio_ = waiting_play_ = false;
        peak_ = 0;
        turn_audio_ = false;
        reply_.clear();
        if (!std::strcmp(next,"listen")) {
            if (id > last_ended_turn_) last_ended_turn_ = id;
            phase_ = Phase::Listen;
            last_ = now;
            return Result::Ok;
        }
        // next == "home": commit the prepared page / sleep state and close the
        // conversation on this connection.
        if (control_action_ == ControlAction::ShowPage) {
            home_event_.action = ControlAction::ShowPage;
            home_event_.page = control_page_;
            home_event_.scene = ControlScene::Normal;
            std::snprintf(home_event_.city, sizeof(home_event_.city), "%s", control_city_);
            std::snprintf(home_event_.text, sizeof(home_event_.text), "%s", control_text_);
            std::snprintf(home_event_.updated, sizeof(home_event_.updated), "%s", control_updated_);
            std::snprintf(home_event_.lunar, sizeof(home_event_.lunar), "%s", control_lunar_);
            home_event_.temperature = control_temp_;
            home_event_.has_temperature = control_has_temp_;
            has_home_event_ = true;
        } else if (control_action_ == ControlAction::SetScene) {
            home_event_.action = ControlAction::SetScene;
            home_event_.scene = control_scene_;
            home_event_.page = ControlPage::None;
            has_home_event_ = true;
        }
        weather_ = false;
        stop();
        last_ = now;
        return Result::Ok;
    } else if (!std::strcmp(type,"agent.command")) {
        const char* action = field(root.get(),"action");
        if (!action) return Result::BadControl;
        const char* rid = field(root.get(),"request_id");
        if (!rid && (!std::strcmp(action,"show_weather") || !std::strcmp(action,"end_session"))) {
            weather_ = !std::strcmp(action,"show_weather");
            stop();
        } else if (control_v1_) {
            ControlCommand cmd{};
            if (!parse_control_command(root.get(), now, cmd)) return Result::BadControl;
            // A control action must belong to the current spoken turn while
            // the session is in Thinking; stale/expired commands get a failure
            // result rather than tearing down the connection.
            if (!cmd.turn_id || !turn_id_ || cmd.turn_id != turn_id_) {
                cmd.valid = false;
                std::snprintf(cmd.error_code, sizeof(cmd.error_code), "stale_turn");
            } else if (phase_ != Phase::Thinking) {
                cmd.valid = false;
                std::snprintf(cmd.error_code, sizeof(cmd.error_code), "expired");
            }
            if (cmd_count_ < 4) {
                commands_[(cmd_head_ + cmd_count_) % 4] = cmd;
                ++cmd_count_;
            }
            if (cmd.valid) {
                std::snprintf(control_request_id_, sizeof(control_request_id_), "%s", cmd.request_id);
                control_turn_id_ = cmd.turn_id;
                control_action_ = cmd.action;
                control_page_ = cmd.page;
                control_scene_ = cmd.scene;
                std::snprintf(control_city_, sizeof(control_city_), "%s", cmd.page_city);
                std::snprintf(control_text_, sizeof(control_text_), "%s", cmd.page_text);
                std::snprintf(control_updated_, sizeof(control_updated_), "%s", cmd.page_updated);
                std::snprintf(control_lunar_, sizeof(control_lunar_), "%s", cmd.page_lunar);
                control_temp_ = cmd.page_temp;
                control_has_temp_ = cmd.has_page_temp;
            }
            last_ = now;
        }
    } else if (std::strcmp(type,"agent.activity")) {
        return Result::Ok; // pong and unknown optional events are not user activity
    }
    last_ = now;
    return Result::Ok;
}

bool Session::accept(void* ctx, const Pcm& block, uint16_t seq) {
    auto& self = *static_cast<Session*>(ctx);
    auto& stats = self.stats_;
    if (!self.turn_audio_) {
        // First valid frame of this turn: start a fresh peak estimate.
        self.turn_audio_ = true;
        self.peak_ = 0;
    }
    for (int16_t sample:block) {
        const int magnitude=sample<0?-int(sample):int(sample);
        if (uint32_t(magnitude)>self.peak_) self.peak_=uint32_t(magnitude);
    }
    if (self.phase_==Phase::Thinking) self.phase_=Phase::Buffer;
    if (!self.frames_.push(block)) {
        // The server aims for a 200-350 ms lead, but Wi-Fi, TLS and task
        // scheduling can still deliver a burst. Drop the oldest queued frame
        // instead of ending the whole turn: playback stays at real time and
        // catches up after the burst. A sustained rate error still shows up
        // as dropped frames in the status page.
        ++stats.dropped;
        ++self.turn_drops_;
        self.frames_.drop_oldest();
        if (!self.frames_.push(block)) return false;
    }
    if (stats.received && uint16_t(self.prev_+1)!=seq) ++stats.gaps;
    self.prev_ = seq;
    ++stats.received;
    stats.high_water = std::max(stats.high_water,uint32_t(self.frames_.size()));
    // The server already keeps ~200-350 ms queued. Waiting for only two
    // frames saves 40 ms of first-audio latency without risking starvation.
    if (self.frames_.size()>=2) {
        if (self.phase_==Phase::Buffer) {
            self.turn_resume_water_ = uint32_t(self.frames_.size());
            stats.resume_water = self.turn_resume_water_;
        }
        self.phase_ = Phase::Play;
    }
    return true;
}

Result Session::receive(uint8_t op, const uint8_t* data, size_t n, bool end, uint32_t now) {
    if (op>=8) return Result::Ok; // transport handles ping, pong and close
    if (phase_==Phase::Idle || phase_==Phase::Closed || phase_==Phase::Fault)
        return Result::BadControl;
    if (discard_) {
        // Drop the remainder of the message that was in flight at cancel time.
        if (n) last_=now;
        if (end) { discard_=false; used_=0; opcode_=0; }
        return Result::Ok;
    }
    Result rc = Result::Ok;
    if (op!=0) {
        if (opcode_!=0 || op>2) rc = Result::BadControl;
        else opcode_=op;
    }
    if (rc==Result::Ok && opcode_==1) {
        if (n>text_.size()-1-used_) rc = Result::Overflow;
        else {
            if (n) std::memcpy(text_.data()+used_,data,n);
            used_ += n;
            if (end) rc=control(now);
        }
    } else if (rc==Result::Ok && opcode_==2 &&
               (phase_==Phase::Buffer || phase_==Phase::Play || phase_==Phase::Thinking)) {
        const auto before=stats_.received;
        rc = decoder_.feed(data,n,end,accept,this);
        stats_.crc_errors=decoder_.crc_errors;
        if (waiting_audio_ && stats_.received!=before) {
            stats_.first_audio_ms=now-request_at_;
            waiting_audio_=false;
        }
        if (n) last_=now;
    } else if (rc==Result::Ok && opcode_==2 &&
               (phase_==Phase::Cancel || phase_==Phase::Recognize)) {
        // Frames already in flight from the old turn are discarded until the
        // server establishes the new boundary on this socket.
        if (n) last_=now;
    } else rc=Result::BadControl;
    if (end) { used_=0; opcode_=0; }
    if (rc!=Result::Ok) stop(true);
    return rc;
}

bool Session::playback(Pcm& block, uint32_t now) {
    if (phase_!=Phase::Play && phase_!=Phase::Drain) return false;
    if (frames_.pop(block)) {
        played_ms_+=kFrameMs;
        if (gap_start_) {
            // The audible gap lasts until the first real frame after Buffer,
            // not just the single tick that first observed the empty queue.
            const uint32_t gap=now-gap_start_>=kFrameMs?now-gap_start_:kFrameMs;
            stats_.gap_ms+=gap;
            turn_gap_+=gap;
            stats_.max_gap_ms=std::max(stats_.max_gap_ms,gap);
            turn_max_gap_=std::max(turn_max_gap_,gap);
            gap_start_=0;
        }
        if (waiting_play_) {
            stats_.first_play_ms=timing_started_?now-request_at_:0;
            first_play_valid_=true;
            waiting_play_=false;
        }
        if (phase_==Phase::Play) {
            const uint32_t level=uint32_t(frames_.size());
            if (!turn_low_water_valid_ || level<turn_low_water_) {
                turn_low_water_=level;
                turn_low_water_valid_=true;
            }
        }
        return true;
    }
    if (phase_==Phase::Drain) {
        report_.turn = turn_id_;
        report_.first_queue_ms = stats_.first_audio_ms;
        report_.first_play_ms = first_play_valid_ ? stats_.first_play_ms : 0;
        report_.has_first_play = first_play_valid_;
        report_.request_origin = request_seen_;
        report_.done_ms = 0;
        report_.underruns = turn_underruns_;
        report_.gap_ms = turn_gap_;
        report_.max_gap_ms = turn_max_gap_;
        report_.drops = turn_drops_;
        report_.low_water = turn_low_water_valid_ ? turn_low_water_ : 0;
        report_.resume_water = turn_resume_water_;
        phase_=Phase::Tail;
        last_=now;
        return false;
    }
    turn_low_water_=0;
    turn_low_water_valid_=true;
    ++stats_.underruns;
    ++turn_underruns_;
    // Mark when the audible gap starts; it is accumulated when a real frame
    // is played again (or at audio.done if the turn never resumes).
    if (!gap_start_) gap_start_=now;
    phase_=Phase::Buffer;
    last_=now;
    block.fill(0);
    return true;
}

bool Session::take_report(PlaybackReport& out) {
    if (!report_pending_) return false;
    report_pending_ = false;
    out = report_;
    report_ = {};
    return true;
}

void Session::tick(uint32_t now) {
    const uint32_t dt=now-last_;
    switch (phase_) {
        case Phase::Hello: if (dt>12000) stop(true); break;
        case Phase::Greeting:
            if (dt>=3000) { phase_=Phase::Listen; last_=now; }
            break;
        case Phase::Listen:
            if (!notice_.empty() && now-notice_at_>=3000) { notice_.clear(); notice_error_ = false; }
            if (idle_ms_ && dt>idle_ms_) stop();
            break;
        case Phase::Thinking: if (dt>45000) stop(true); break;
        case Phase::Recognize: if (dt>15000) stop(true); break;
        case Phase::Cancel: if (dt>5000) stop(true); break;
        case Phase::Drain: case Phase::Play: case Phase::Buffer:
            if (dt>5000) stop(true);
            break;
        case Phase::Tail:
            // Dynamic tail: quiet replies need 120 ms, loud ones 160 ms.
            if (dt>=tail_ms_) {
                report_.done_ms = timing_started_ ? now-request_at_ : 0;
                report_pending_ = true;
                if (turn_id_ > last_ended_turn_) last_ended_turn_ = turn_id_;
                phase_=Phase::Listen;
                last_=now;
            }
            break;
        default: break;
    }
}
}  // namespace yee
