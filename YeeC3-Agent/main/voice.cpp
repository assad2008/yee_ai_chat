#include "voice.hpp"
#include "ws_client.hpp"
#include "screen.hpp"
#include "endpoint.hpp"
#include "xmini.hpp"
#include "wifi.hpp"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include <ctime>

namespace yee {
namespace {
Link link;
std::string uri,token,headers;
bool expect_greeting=true,worker_ready=false,portal_mode=false;
Probe probe;
bool maintaining=false, heartbeat_busy=false;
uint32_t checked_at=0, next_check=0;
unsigned missed=0;
uint8_t peak_level=0;

bool clock_ready() {
    return uri.rfind("wss://",0)!=0 || std::time(nullptr)>=1700000000;
}
void voice_io(void*) {
    Pcm pcm{};
    bool sounding=false;
    for (;;) {
        bool play,listen,tail;
        uint32_t epoch;
        {
            Lock lock(link.mutex);
            auto& call=link.call;
            epoch=call.epoch();
            play=call.session.playback(pcm,now_ms());
            listen=call.session.listening();
            tail=call.session.phase()==Phase::Tail;
            if (sounding && !play && !tail) {
                xmini::speaker(false);
                sounding=false;
            }
            if (play && !sounding) {
                xmini::speaker(true);
                sounding=true;
            }
        }
        if (!play && !listen) {
            vTaskDelay(pdMS_TO_TICKS(5));
            continue;
        }
        const bool ok=play?xmini::play(pcm):xmini::capture(pcm);
        const auto level=ok && listen ? ui::input_level(pcm) : 0;
        Lock lock(link.mutex);
        auto& call=link.call;
        if (epoch!=call.epoch()) continue;
        if (listen && call.session.listening() && level>peak_level) peak_level=uint8_t(level);
        if (!ok) call.fail(Failure::Codec,now_ms());
        else if (listen && call.session.listening() && !call.mic.capture(pcm,now_ms()))
            call.fail(Failure::Lag,now_ms());
    }
}
void network_worker(void*) {
    for (;;) {
        bool check=false, start=false, pulse=false;
        {
            Lock lock(link.mutex);
            if (!portal_mode && !maintaining && worker_ready) {
                const auto now=now_ms();
                if (!link.call.busy()) set_voice_priority(false);
                if (!online() && !link.call.busy()) {
                    probe.result=Check::Offline;
                    next_check=now;
                }
                check=link.checking;
                if (!check && link.call.busy())
                    start=link.call.begin(now,online(),clock_ready(),expect_greeting);
                if (!check && !link.call.busy() && online() && int32_t(now-next_check)>=0) {
                    check=true;
                    pulse=probe.usable() && probe.heartbeat;
                    heartbeat_busy=true;
                    if (!probe.usable()) probe.result=Check::Running;
                }
            }
        }
        if (check) {
            Probe result;
            if (!online()) result.result=Check::Offline;
            else if (!clock_ready()) result.result=Check::Clock;
            else result=check_service(uri,token,pulse);
            Lock lock(link.mutex);
            checked_at=now_ms();
            if (pulse) result.idle_s=probe.idle_s;
            const bool transient=result.result==Check::Network || result.http>=500;
            if (pulse && transient && missed==0) {
                ++missed;
                next_check=checked_at+3000;
            } else {
                missed=0;
                // Only clear transport faults after a successful full recheck.
                // An audio or protocol failure still needs the user's attention.
                const auto fault=link.call.failure();
                if (!pulse && result.usable() && !link.call.busy() &&
                    (fault==Failure::Offline || fault==Failure::Clock ||
                     fault==Failure::Connect || fault==Failure::Lost))
                    link.call.cancel();
                probe=result;
                next_check=checked_at+(result.usable()?20000:result.result==Check::Running?2000:result.result==Check::Clock?2000:10000);
            }
            link.checking=heartbeat_busy=false;
        } else if (start) {
            run_socket(link,uri,headers,online);
            set_voice_priority(false);
            Lock lock(link.mutex);
            const auto fault=link.call.failure();
            if (!link.call.busy() && (fault==Failure::Connect || fault==Failure::Lost)) {
                probe.result=Check::Network;
                next_check=now_ms()+10000;
            } else next_check=now_ms();
        }
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}
} // namespace

bool start_audio_workers(const Settings& cfg,bool sound) {
    if (!valid(cfg) || !endpoint(cfg.root,cfg.allow_http,uri)) return false;
    expect_greeting=cfg.expect_greeting;
    token=cfg.token;
    headers="Authorization: Bearer "+token+"\r\n";
    if (xTaskCreate(network_worker,"voice_ws",9216,nullptr,5,nullptr)!=pdPASS) return false;
    const bool audio=sound && xTaskCreate(voice_io,"pcm",5120,nullptr,8,nullptr)==pdPASS;
    Lock lock(link.mutex);
    worker_ready=true;
    link.checking=true;
    probe.result=Check::Running;
    link.audio_ready=audio;
    return audio;
}
void toggle_voice() {
    Lock lock(link.mutex);
    if (!link.audio_ready || link.checking || portal_mode || maintaining) return;
    if (!link.call.busy() && !probe.usable()) {
        if (!heartbeat_busy) {
            link.checking=true;
            probe.result=Check::Running;
        }
        return;
    }
    link.call.press(now_ms());
    set_voice_priority(true);
    xmini::speaker(false);
}
void stop_voice() {
    Lock lock(link.mutex);
    portal_mode=true;
    // A queued manual check cannot start once we have switched to the AP.
    link.checking=false;
    link.call.cancel();
    xmini::speaker(false);
}
bool set_maintenance(bool enter) {
    Lock lock(link.mutex);
    if (enter && (maintaining || link.checking || heartbeat_busy || link.call.busy())) return false;
    maintaining=enter;
    return true;
}
bool request_check() {
    Lock lock(link.mutex);
    if (!worker_ready || portal_mode || maintaining || heartbeat_busy || link.checking || link.call.busy()) return false;
    probe={};
    probe.result=Check::Running;
    link.checking=true;
    return true;
}
Diagnostics diagnostics() {
    Lock lock(link.mutex);
    auto d=inspect(link.call,probe,link.audio_ready);
    d.maintenance=maintaining || heartbeat_busy || link.checking || link.call.busy();
    d.checked_ago=checked_at?(now_ms()-checked_at)/1000:0;
    return d;
}
void snapshot(VoiceDisplay& view) {
    Lock lock(link.mutex);
    const auto& session=link.call.session;
    const auto p=session.phase();
    view.state=inspect(link.call,probe,link.audio_ready);
    view.level=session.listening()?peak_level:0;
    peak_level=0;
    view.played_ms=session.played_ms();
    if (p==Phase::Thinking) view.caption=session.question();
    else if (p==Phase::Buffer || p==Phase::Play || p==Phase::Drain || p==Phase::Tail)
        view.caption=session.reply();
    else view.caption.clear();
    // Keep one diagnostic line per failure transition on the serial log. The
    // status page resets most counters when the next call starts, so this is
    // the only place that catches a transient audio burst after the fact.
    static Failure last=Failure::None;
    if (view.state.error!=last) {
        const auto& a=view.state.audio;
        if (view.state.error!=Failure::None)
            ESP_LOGW("voice","failure=%s phase=%s high_water=%u underruns=%u down_drops=%u",
                     label(view.state.error),name(p),unsigned(a.high_water),
                     unsigned(a.underruns),unsigned(a.dropped));
        else ESP_LOGI("voice","recovered");
        last=view.state.error;
    }
}
} // namespace yee
