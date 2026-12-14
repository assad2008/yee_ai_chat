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
#include <cstring>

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

// Audio lifecycle is owned by voice_io.  Other tasks only set requests under
// link.mutex; codec I/O never runs while the mutex is held.
constexpr uint32_t kAudioIdleGraceMs=2000;
bool audio_open=false,audio_fault=false,audio_suspending=false,press_after_resume=false;
uint32_t press_at=0,audio_active_at=0;
TaskHandle_t voice_task=nullptr,network_task=nullptr;
void notify_voice() { if (voice_task) xTaskNotifyGive(voice_task); }
void notify_network() { if (network_task) xTaskNotifyGive(network_task); }

bool clock_ready() {
    return uri.rfind("wss://",0)!=0 || std::time(nullptr)>=1700000000;
}
Phase last_phase=Phase::Idle;
void note_phase(Phase phase) {
    // Only boundaries need an immediate repaint; the normal 200 ms cadence
    // stays in place otherwise to keep the idle power profile.
    if (phase==last_phase) return;
    last_phase=phase;
    notify_screen();
}
void voice_io(void*) {
    Pcm pcm{};
    bool sounding=false;
    voice_task=xTaskGetCurrentTaskHandle();
    for (;;) {
        bool resume=false,press_now=false,suspend=false;
        {
            Lock lock(link.mutex);
            if (press_after_resume) {
                if (!audio_suspending) {
                    if (!audio_open) resume=true;
                    else press_now=true;
                }
            }
            if (!resume && !press_now) {
                const auto now=now_ms();
                auto& call=link.call;
                if (call.busy()) audio_active_at=now;
                suspend=audio_open && !audio_suspending && !call.busy() &&
                    !press_after_resume &&
                    (portal_mode || now-audio_active_at>=kAudioIdleGraceMs);
                if (suspend) audio_suspending=true;
            }
        }
        if (resume) {
            const bool ok=xmini::codec_resume();
            Lock lock(link.mutex);
            audio_suspending=false;
            if (!ok) {
                audio_fault=true;
                press_after_resume=false;
                ESP_LOGE("voice","codec resume failed");
            } else {
                audio_open=true;
                audio_fault=false;
                audio_active_at=now_ms();
            }
            continue;
        }
        if (press_now) {
            Lock lock(link.mutex);
            if (!portal_mode && press_after_resume && audio_open && !audio_suspending) {
                press_after_resume=false;
                link.call.press(press_at);
                set_voice_priority(true);
                xmini::speaker(false);
                notify_network();
            }
            continue;
        }
        if (suspend) {
            const bool ok=xmini::codec_suspend();
            Lock lock(link.mutex);
            audio_suspending=false;
            if (ok) {
                audio_open=false;
                sounding=false;
                ESP_LOGI("voice","audio suspended");
            } else ESP_LOGW("voice","audio suspend failed");
            audio_active_at=now_ms();
            continue;
        }

        bool play,listen,tail;
        uint32_t epoch;
        {
            Lock lock(link.mutex);
            auto& call=link.call;
            epoch=call.epoch();
            play=call.session.playback(pcm,now_ms());
            listen=call.session.listening();
            tail=call.session.phase()==Phase::Tail;
            note_phase(call.session.phase());
            if (call.busy() || play || listen || tail) audio_active_at=now_ms();
            if (sounding && !play && !tail) {
                xmini::speaker(false);
                sounding=false;
            }
            if (play && !sounding && audio_open) {
                xmini::speaker(true);
                sounding=true;
            }
        }
        if (!play && !listen) {
            uint32_t wait=5;
            {
                Lock lock(link.mutex);
                if (!link.call.busy() && !press_after_resume && !audio_suspending) {
                    if (audio_open) {
                        const uint32_t elapsed=now_ms()-audio_active_at;
                        wait=elapsed<kAudioIdleGraceMs?kAudioIdleGraceMs-elapsed:0;
                    } else wait=portMAX_DELAY;
                }
            }
            if (wait==portMAX_DELAY) ulTaskNotifyTake(pdTRUE,portMAX_DELAY);
            else if (wait) ulTaskNotifyTake(pdTRUE,pdMS_TO_TICKS(wait));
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
    network_task=xTaskGetCurrentTaskHandle();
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
            else {
                result=check_service(uri,token,pulse);
                // Heartbeat requests skip /healthz; keep the last version if
                // an older server does not include it in /device.
                if (pulse && !result.version[0])
                    std::memcpy(result.version,probe.version,sizeof(result.version));
            }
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
            apply_wifi_ps(WifiPs::None);
            run_socket(link,uri,headers,online);
            set_voice_priority(false);
            Lock lock(link.mutex);
            const auto fault=link.call.failure();
            if (!link.call.busy() && (fault==Failure::Connect || fault==Failure::Lost)) {
                probe.result=Check::Network;
                next_check=now_ms()+10000;
            } else next_check=now_ms();
        }
        if (online()) {
            bool idle;
            {
                Lock lock(link.mutex);
                idle=!link.call.busy() && !link.checking && !maintaining && !portal_mode;
            }
            apply_wifi_ps(idle?WifiPs::MinModem:WifiPs::None);
        }
        uint32_t wait=200;
        {
            Lock lock(link.mutex);
            if (!portal_mode && !maintaining && worker_ready) {
                if (link.checking) wait=0;
                else if (online()) {
                    const auto now=now_ms();
                    const int32_t left=int32_t(next_check)-int32_t(now);
                    wait=left<=0?0:uint32_t(left);
                    // While a lost session waits for its 1 s / 4 s retry,
                    // sleep until that deadline instead of recalculating 0.
                    const auto retry=link.call.retry_in(now);
                    if (retry>wait) wait=retry;
                    if (wait>20000) wait=20000;
                    // Never hot-spin the only idle task when nothing is due.
                    if (!wait) wait=20;
                } else wait=200;
            }
        }
        if (wait) ulTaskNotifyTake(pdTRUE,pdMS_TO_TICKS(wait));
    }
}
} // namespace

bool start_audio_workers(const Settings& cfg,bool sound) {
    if (!valid(cfg) || !endpoint(cfg.root,cfg.allow_http,uri)) return false;
    expect_greeting=cfg.expect_greeting;
    token=cfg.token;
    headers="Authorization: Bearer "+token+"\r\n";
    // The first conversation starts from full performance; the worker relaxes
    // the radio only after it confirms that no call is active.
    apply_wifi_ps(WifiPs::None);
    if (xTaskCreate(network_worker,"voice_ws",9216,nullptr,5,nullptr)!=pdPASS) return false;
    const bool audio=sound && xTaskCreate(voice_io,"pcm",5120,nullptr,8,nullptr)==pdPASS;
    Lock lock(link.mutex);
    worker_ready=true;
    link.checking=true;
    probe.result=Check::Running;
    link.audio_ready=audio;
    // codec_open() already resumed the codec; voice_io will suspend it after
    // the idle grace period unless a conversation starts first.
    audio_open=sound;
    audio_fault=false;
    audio_suspending=false;
    press_after_resume=false;
    audio_active_at=now_ms();
    // The new tasks can run before this state is published.  Wake them once
    // the handles and initial audio state are visible.
    notify_voice();
    notify_network();
    return audio;
}
void toggle_voice() {
    const auto now=now_ms();
    Lock lock(link.mutex);
    if (!link.audio_ready || link.checking || portal_mode || maintaining) return;
    if (!link.call.busy() && !probe.usable()) {
        if (!heartbeat_busy) {
            link.checking=true;
            probe.result=Check::Running;
        }
        notify_network();
        return;
    }
    // Do not start the session until the codec is actually running.  voice_io
    // resumes it and then applies the same press, in order, under this lock.
    if (!audio_open || audio_suspending) {
        press_after_resume=true;
        press_at=now;
        notify_voice();
        return;
    }
    link.call.press(now);
    set_voice_priority(true);
    xmini::speaker(false);
    notify_network();
    // The audio task may be in its remaining idle-grace sleep. Wake it too, or
    // a quick second press waits up to the rest of the 2 s grace before the
    // first frame is captured.
    notify_voice();
}
void stop_voice() {
    apply_wifi_ps(WifiPs::None);
    Lock lock(link.mutex);
    portal_mode=true;
    // A queued manual check cannot start once we have switched to the AP.
    link.checking=false;
    press_after_resume=false;
    link.call.cancel();
    xmini::speaker(false);
    notify_voice();
    notify_network();
}
bool set_maintenance(bool enter) {
    Lock lock(link.mutex);
    if (enter && (maintaining || link.checking || heartbeat_busy || link.call.busy())) return false;
    maintaining=enter;
    if (!enter) notify_network();
    return true;
}
bool request_check() {
    Lock lock(link.mutex);
    if (!worker_ready || portal_mode || maintaining || heartbeat_busy || link.checking || link.call.busy()) return false;
    probe={};
    probe.result=Check::Running;
    link.checking=true;
    notify_network();
    return true;
}
Diagnostics diagnostics() {
    Lock lock(link.mutex);
    auto d=inspect(link.call,probe,link.audio_ready && !audio_fault);
    if (audio_fault && d.error==Failure::None) d.error=Failure::Codec;
    d.audio_open=audio_open;
    d.audio_fault=audio_fault;
    d.maintenance=maintaining || heartbeat_busy || link.checking || link.call.busy();
    d.checked_ago=checked_at?(now_ms()-checked_at)/1000:0;
    return d;
}
void snapshot(VoiceDisplay& view) {
    Lock lock(link.mutex);
    const auto& session=link.call.session;
    const auto p=session.phase();
    view.state=inspect(link.call,probe,link.audio_ready && !audio_fault);
    if (audio_fault && view.state.error==Failure::None) view.state.error=Failure::Codec;
    view.state.audio_open=audio_open;
    view.state.audio_fault=audio_fault;
    view.level=session.listening()?peak_level:0;
    peak_level=0;
    view.played_ms=session.played_ms();
    // "请说" and "识别中" must match the microphone: Recognize means the
    // utterance was committed and upload has already stopped.
    view.recognizing=session.recognizing();
    view.notice=session.notice();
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
