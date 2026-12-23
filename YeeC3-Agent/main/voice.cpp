#include "voice.hpp"
#include "ws_client.hpp"
#include "screen.hpp"
#include "endpoint.hpp"
#include "xmini.hpp"
#include "wifi.hpp"
#include "oled.hpp"
#include "control.hpp"
#include "preferences.hpp"
#include "esp_log.h"
#include "esp_pm.h"
#include "esp_app_desc.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include <atomic>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <mutex>

namespace yee {
namespace {
Link link;
std::string uri,token,headers;
bool expect_greeting=true,worker_ready=false,portal_mode=false;
Probe probe;
bool maintaining=false, heartbeat_busy=false;
uint32_t checked_at=0, next_check=0;
uint32_t last_full_check_ms=0,last_full_connections=0;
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

// ---------------------------------------------------------------------------
// Runtime control state and worker. The control task is the only writer that
// touches persistence/codec/OLED for commands; audio playback still gates the
// PA from voice_io using a short locked snapshot.
// ---------------------------------------------------------------------------
constexpr size_t kControlJsonMax=764;
constexpr uint32_t kHttpEpoch=0xFFFFFFFFu;
struct QueuedControl { ControlCommand cmd; };
struct ResultMessage { uint32_t epoch; char json[kControlJsonMax]; };
QueueHandle_t control_queue=nullptr;
QueueHandle_t result_queue=nullptr;
SemaphoreHandle_t http_done=nullptr;
std::mutex control_mutex;
ControlState control_state;
ControlDedupLog control_dedup;
bool control_ready=false;
std::atomic<bool> http_inflight{false};
char http_result[kControlJsonMax]{};
int http_status_code=500;
std::mutex page_mutex;
PageInfo pending_page;
bool has_pending_page=false;
ControlLedRgb last_led{};
bool last_led_valid=false;

int raw_percent(int raw) { return control_percent_from_raw(raw); }
void fill_control_status(const ControlState& s,ControlStatus& out) {
    out.ready=true;
    out.muted=s.muted;
    out.volume_raw=control_effective_volume_raw(s);
    out.volume_percent=control_effective_volume_percent(s);
    out.resume_percent=s.resume_raw>0?raw_percent(s.resume_raw):75;
    if (s.muted) out.volume_percent=0;
    out.brightness=control_effective_brightness(s);
    out.manual_off=s.manual_off;
    out.dimmed=s.dimmed;
    out.dim_s=control_effective_dim_s(s);
    out.off_s=control_effective_off_s(s);
    out.captions=control_effective_captions(s);
    out.scene=s.scene;
    out.revision=s.revision;
    out.dirty=s.dirty;
    out.save_failed=s.save_failed;
}
bool audio_gate_now() {
    std::lock_guard<std::mutex> lock(control_mutex);
    if (!control_ready) return true;
    return control_audio_gate_open(control_state);
}
void set_outcome_code(ControlOutcome& outcome,const char* code) {
    std::snprintf(outcome.code,sizeof(outcome.code),"%s",code?code:"ok");
}
void set_outcome_persistence(ControlOutcome& outcome,const char* value) {
    std::snprintf(outcome.persistence,sizeof(outcome.persistence),"%s",value?value:"none");
}
void apply_hardware_if_needed(const ControlState& old_state,const ControlState& new_state) {
    const int old_raw=control_effective_volume_raw(old_state);
    const int new_raw=control_effective_volume_raw(new_state);
    const int old_bri=control_effective_brightness(old_state);
    const int new_bri=control_effective_brightness(new_state);
    const bool old_power=!old_state.manual_off;
    const bool new_power=!new_state.manual_off;
    if (old_raw!=new_raw) xmini::codec_set_output(new_raw);
    if (old_bri!=new_bri || old_state.dimmed!=new_state.dimmed)
        display_set_contrast(new_bri,new_state.dimmed);
    if (old_power!=new_power) display_power(new_power);
    notify_voice();
    notify_screen();
}
void execute_control_command(const ControlCommand& cmd) {
    const uint32_t now=now_ms();
    ControlOutcome outcome{};
    ControlState before{};
    bool need_save=false,recordable=false,executed=false;
    ControlPreferences save_payload{};
    bool old_muted=false,new_muted=false,old_dimmed=false,new_dimmed=false;
    bool old_power=true,new_power=true;
    int old_raw=0,new_raw=0,old_bri=0,new_bri=0;
    bool cancelled=false;
    if (cmd.epoch!=kHttpEpoch) {
        Lock lock(link.mutex);
        cancelled=!link.call.active() || link.call.epoch()!=cmd.epoch ||
            link.call.session.phase()!=Phase::Thinking ||
            link.call.session.turn_id()!=cmd.turn_id;
    }
    {
        std::lock_guard<std::mutex> lock(control_mutex);
        if (cancelled) {
            outcome=control_failure(control_state,cmd,"cancelled");
        } else if (cmd.received_ms && uint32_t(now-cmd.received_ms)>cmd.ttl_ms) {
            outcome=control_failure(control_state,cmd,"expired");
        } else {
            ControlOutcome cached{};
            const auto dr=control_dedup_lookup(control_dedup,cmd,now,cached);
            if (dr==ControlDedupResult::Replay) {
                outcome=cached;
            } else if (dr==ControlDedupResult::Conflict) {
                outcome=control_failure(control_state,cmd,"duplicate_conflict");
            } else {
                recordable=executed=true;
                before=control_state;
                old_raw=control_effective_volume_raw(before);
                old_bri=control_effective_brightness(before);
                old_muted=before.muted;
                old_power=!before.manual_off;
                old_dimmed=before.dimmed;
                if (cmd.valid && cmd.action==ControlAction::SetLed && !xmini::led_ready())
                    outcome=control_failure(control_state,cmd,"unsupported");
                else
                    outcome=control_execute(control_state,cmd,now);
                // Always force an LED frame for an explicit LED command, even
                // when the logical state is already "unchanged" (e.g. off).
                if (cmd.action==ControlAction::SetLed) last_led_valid=false;
                if (outcome.needs_save && outcome.success) {
                    need_save=true;
                    save_payload=control_state.prefs;
                    save_payload.saved_revision=control_state.dirty_revision
                        ? control_state.dirty_revision:control_state.revision;
                }
            }
        }
    }
    if (need_save) {
        const bool ok=prefs_save(save_payload);
        std::lock_guard<std::mutex> lock(control_mutex);
        if (ok) {
            const uint32_t captured=save_payload.saved_revision;
            control_state.saved=save_payload;
            control_state.prefs.saved_revision=captured;
            if (control_state.dirty_revision==captured) {
                control_state.dirty=false;
                control_state.save_failed=false;
            } else {
                control_state.dirty_since=now_ms();
            }
            set_outcome_persistence(outcome,"saved");
            outcome.success=true;
            set_outcome_code(outcome,"ok");
            outcome.needs_save=false;
        } else {
            control_state.save_failed=true;
            outcome.success=false;
            set_outcome_code(outcome,"storage_error");
            set_outcome_persistence(outcome,"failed");
            outcome.needs_save=false;
        }
    }
    // Apply hardware changes and roll back the state on failure.
    ControlState after{};
    bool has_hw=false;
    {
        std::lock_guard<std::mutex> lock(control_mutex);
        after=control_state;
        new_raw=control_effective_volume_raw(after);
        new_bri=control_effective_brightness(after);
        new_muted=after.muted;
        new_power=!after.manual_off;
        new_dimmed=after.dimmed;
        has_hw=executed && !need_save && (old_raw!=new_raw || old_muted!=new_muted ||
            old_bri!=new_bri || old_power!=new_power || old_dimmed!=new_dimmed);
    }
    if (has_hw) {
        bool ok=true;
        if (old_raw!=new_raw || old_muted!=new_muted) ok=xmini::codec_set_output(new_raw);
        if (ok && (old_bri!=new_bri || old_dimmed!=new_dimmed))
            ok=display_set_contrast(new_bri,new_dimmed);
        if (ok && old_power!=new_power) ok=display_power(new_power);
        if (ok && new_muted) xmini::speaker(false);
        if (!ok) {
            {
                std::lock_guard<std::mutex> lock(control_mutex);
                control_state=before;
                outcome=control_failure(control_state,cmd,"hardware_error");
            }
            // Best-effort restore of partially applied hardware.
            xmini::codec_set_output(old_raw);
            display_set_contrast(old_bri,old_dimmed);
            display_power(old_power);
        }
        notify_voice();
        notify_screen();
    } else if (outcome.changed || outcome.page_scheduled || outcome.scene_scheduled) {
        notify_screen();
    }
    // Fill network/system/summary readings for status queries.
    if (cmd.action==ControlAction::GetStatus && outcome.success &&
        (cmd.section==ControlSection::Network || cmd.section==ControlSection::System ||
         cmd.section==ControlSection::Summary)) {
        const int rssi=wifi_signal();
        outcome.has_rssi=true;
        outcome.rssi=rssi;
        outcome.has_uptime=true;
        outcome.uptime_s=now_ms()/1000;
        if (cmd.section==ControlSection::Network) {
            const char* level=rssi>=-60?"信号很好":rssi>=-75?"信号还可以":"信号较弱";
            std::snprintf(outcome.summary,sizeof(outcome.summary),"目前 Wi-Fi %s。",level);
        } else if (cmd.section==ControlSection::System) {
            const auto* app=esp_app_get_description();
            std::snprintf(outcome.summary,sizeof(outcome.summary),"固件版本 %s，已运行 %u 秒。",
                          app?app->version:"unknown",unsigned(outcome.uptime_s));
        } else {
            if (outcome.muted) std::snprintf(outcome.summary,sizeof(outcome.summary),"设备运行正常，当前静音。");
            else std::snprintf(outcome.summary,sizeof(outcome.summary),"设备运行正常。");
        }
    }
    // Fill battery reading for status queries; absent/unreadable hardware fails
    // as unsupported instead of inventing a percentage.
    if (cmd.action==ControlAction::GetStatus && cmd.section==ControlSection::Battery) {
        int percent=0;
        if (outcome.success && xmini::battery_level(percent)) {
            outcome.has_battery=true;
            outcome.battery_percent=percent;
        } else {
            outcome.success=false;
            outcome.has_battery=false;
            set_outcome_code(outcome,"unsupported");
        }
    }
    if (recordable) {
        std::lock_guard<std::mutex> lock(control_mutex);
        control_dedup_record(control_dedup,cmd,outcome,now);
    }
    const uint32_t elapsed=cmd.received_ms?uint32_t(now_ms()-cmd.received_ms):0;
    const std::string json=control_format_result(cmd,outcome,elapsed);
    if (cmd.epoch==kHttpEpoch) {
        int status=200;
        if (!outcome.success) {
            if (!std::strcmp(outcome.code,"invalid_params") || !std::strcmp(outcome.code,"unsupported"))
                status=400;
            else if (!std::strcmp(outcome.code,"busy") || !std::strcmp(outcome.code,"revision_conflict") ||
                     !std::strcmp(outcome.code,"stale_turn") || !std::strcmp(outcome.code,"expired") ||
                     !std::strcmp(outcome.code,"duplicate_conflict"))
                status=409;
            else status=500;
        }
        {
            std::lock_guard<std::mutex> lock(control_mutex);
            std::snprintf(http_result,sizeof(http_result),"%s",json.c_str());
            http_status_code=status;
        }
        if (http_done) xSemaphoreGive(http_done);
    } else if (result_queue && json.size()<kControlJsonMax) {
        ResultMessage msg{};
        msg.epoch=cmd.epoch;
        std::snprintf(msg.json,sizeof(msg.json),"%s",json.c_str());
        xQueueSend(result_queue,&msg,0);
        notify_network();
    }
}
int control_session_phase_code() {
    Lock lock(link.mutex);
    const auto& call=link.call;
    if (call.failure()!=Failure::None || call.session.phase()==Phase::Fault) return 4;
    switch (call.session.phase()) {
        case Phase::Listen: return 1;
        case Phase::Thinking:
        case Phase::Recognize:
        case Phase::Cancel: return 2;
        case Phase::Buffer:
        case Phase::Play:
        case Phase::Drain:
        case Phase::Tail: return 3;
        default: return 0;
    }
}
void update_led_output() {
    if (!xmini::led_ready()) return;
    ControlState snapshot{};
    {
        std::lock_guard<std::mutex> lock(control_mutex);
        if (!control_ready) return;
        snapshot=control_state;
    }
    const int phase=control_session_phase_code();
    const ControlLedRgb rgb=control_led_output(snapshot,now_ms(),phase);
    if (last_led_valid && rgb.r==last_led.r && rgb.g==last_led.g && rgb.b==last_led.b) return;
    if (rgb.r==0 && rgb.g==0 && rgb.b==0) xmini::led_off();
    else xmini::led_set(rgb.r,rgb.g,rgb.b);
    last_led=rgb;
    last_led_valid=true;
}
void control_worker(void*) {
    uint32_t next_save_attempt=0;
    for (;;) {
        QueuedControl item{};
        const bool got=control_queue && xQueueReceive(control_queue,&item,pdMS_TO_TICKS(100))==pdTRUE;
        if (got) execute_control_command(item.cmd);
        const uint32_t now=now_ms();
        ControlPreferences payload{};
        bool due=false;
        uint32_t captured=0;
        bool conversation_busy=false;
        {
            Lock lock(link.mutex);
            conversation_busy=link.call.busy();
        }
        if (!conversation_busy && now>=next_save_attempt) {
            std::lock_guard<std::mutex> lock(control_mutex);
            if (control_ready && control_should_commit(control_state,now,3000)) {
                due=true;
                payload=control_state.prefs;
                captured=control_state.dirty_revision?control_state.dirty_revision:control_state.revision;
                payload.saved_revision=captured;
            }
        }
        if (due) {
            const bool ok=prefs_save(payload);
            {
                std::lock_guard<std::mutex> lock(control_mutex);
                if (ok) {
                    control_state.saved=payload;
                    control_state.prefs.saved_revision=captured;
                    if (control_state.dirty_revision==captured) {
                        control_state.dirty=false;
                        control_state.save_failed=false;
                    } else {
                        control_state.dirty_since=now_ms();
                    }
                    next_save_attempt=0;
                } else {
                    control_state.save_failed=true;
                    next_save_attempt=now_ms()+5000;
                }
            }
        }
        update_led_output();
    }
}
void control_reset_for_connection() {
    ControlState before{};
    bool changed=false;
    {
        std::lock_guard<std::mutex> lock(control_mutex);
        if (!control_ready) return;
        before=control_state;
        control_reset_session(control_state,now_ms());
        control_dedup_clear(control_dedup);
        changed=control_effective_volume_raw(before)!=control_effective_volume_raw(control_state) ||
            control_effective_brightness(before)!=control_effective_brightness(control_state) ||
            control_effective_captions(before)!=control_effective_captions(control_state);
    }
    ResultMessage dropped{};
    while (result_queue && xQueueReceive(result_queue,&dropped,0)==pdTRUE) {}
    if (changed) {
        ControlState after{};
        { std::lock_guard<std::mutex> lock(control_mutex); after=control_state; }
        apply_hardware_if_needed(before,after);
    }
}
bool hook_accept_command(void*,const ControlCommand& cmd) {
    if (!control_queue) return false;
    QueuedControl item{};
    item.cmd=cmd;
    return xQueueSend(control_queue,&item,0)==pdTRUE;
}
bool hook_take_result(void*,char* out,size_t cap,uint32_t* epoch) {
    if (!result_queue) return false;
    ResultMessage msg{};
    if (xQueueReceive(result_queue,&msg,0)!=pdTRUE) return false;
    const size_t length=std::strlen(msg.json);
    if (!out || cap<=length) return false;
    std::memcpy(out,msg.json,length+1);
    if (epoch) *epoch=msg.epoch;
    return true;
}
size_t hook_build_hello(void*,char* out,size_t cap) {
    std::string hello;
    {
        std::lock_guard<std::mutex> lock(control_mutex);
        uint32_t features=kControlFeatureWeatherPage|kControlFeatureCalendarPage;
        if (xmini::led_ready()) features|=kControlFeatureLed;
        if (xmini::battery_ready()) features|=kControlFeatureBattery;
        const auto* app=esp_app_get_description();
        hello=control_format_hello(control_state,features,app?app->version:nullptr);
    }
    if (!out || cap<=hello.size()) return 0;
    std::memcpy(out,hello.data(),hello.size());
    out[hello.size()]=0;
    return hello.size();
}
void hook_home(void*,const HomeEvent& event) {
    if (event.action==ControlAction::ShowPage) {
        std::lock_guard<std::mutex> lock(page_mutex);
        pending_page=PageInfo{};
        pending_page.page=event.page;
        std::snprintf(pending_page.city,sizeof(pending_page.city),"%s",event.city);
        std::snprintf(pending_page.text,sizeof(pending_page.text),"%s",event.text);
        std::snprintf(pending_page.updated,sizeof(pending_page.updated),"%s",event.updated);
        std::snprintf(pending_page.lunar,sizeof(pending_page.lunar),"%s",event.lunar);
        pending_page.temperature=event.temperature;
        pending_page.has_temperature=event.has_temperature;
        has_pending_page=true;
        notify_screen();
    } else if (event.action==ControlAction::SetScene && event.scene==ControlScene::Sleep) {
        notify_screen();
    }
}
ControlHooks control_hooks{nullptr,hook_accept_command,hook_take_result,hook_home,hook_build_hello};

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
                if (!link.call.busy()) set_voice_priority(false);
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
                sounding=false;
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
        const bool gate=audio_gate_now();
        {
            Lock lock(link.mutex);
            auto& call=link.call;
            epoch=call.epoch();
            play=call.session.playback(pcm,now_ms());
            listen=call.session.listening();
            if (listen && last_phase!=Phase::Listen) call.note_mic_ready(now_ms());
            tail=call.session.phase()==Phase::Tail;
            note_phase(call.session.phase());
            if (call.busy() || play || listen || tail) audio_active_at=now_ms();
            if (sounding && ((!play && !tail) || !gate || !audio_open)) {
                xmini::speaker(false);
                sounding=false;
            }
            if (play && !sounding && audio_open && gate) {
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
        else if (listen && call.session.listening()) {
            const bool ready=call.mic_ready();
            if (!call.mic.capture(pcm,now_ms())) call.fail(Failure::Lag,now_ms());
            else if (!ready && call.mic_ready()) {
                call.note_mic_ready(now_ms());
                // Do not wait for the next 200 ms OLED refresh after DMA drain.
                notify_screen();
            }
        }
    }
}
void network_worker(void*) {
    network_task=xTaskGetCurrentTaskHandle();
    esp_pm_lock_handle_t fast=nullptr;
    if (uri.rfind("wss://",0)==0 &&
        esp_pm_lock_create(ESP_PM_CPU_FREQ_MAX,0,"voice_tls",&fast)!=ESP_OK)
        fast=nullptr;
    for (;;) {
        bool check=false, start=false, pulse=false;
        {
            Lock lock(link.mutex);
            if (!portal_mode && !maintaining && worker_ready) {
                const auto now=now_ms();
                if (!link.call.busy() && !press_after_resume) set_voice_priority(false);
                if (!online() && !link.call.busy()) {
                    probe.result=Check::Offline;
                    next_check=now;
                }
                check=link.checking;
                if (!check && link.call.busy())
                    start=link.call.begin(now,online(),clock_ready(),expect_greeting);
                if (!check && !link.call.busy() && !press_after_resume && online() && int32_t(now-next_check)>=0) {
                    check=true;
                    pulse=probe.usable() && probe.heartbeat;
                    heartbeat_busy=true;
                    if (!probe.usable()) probe.result=Check::Running;
                }
            }
        }
        // Keep idle DFS/light sleep. Only boost while checking or serving a
        // secure call, including the handshake performed by the WS task.
        const bool boosted=(check || start) && fast && esp_pm_lock_acquire(fast)==ESP_OK;
        if (check) {
            Probe result;
            if (!online()) result.result=Check::Offline;
            else if (!clock_ready()) result.result=Check::Clock;
            else {
                if (uri.rfind("wss://",0)==0) apply_wifi_ps(WifiPs::None);
                result=check_service(uri,token,pulse);
                // Heartbeat requests skip /healthz; keep the last version if
                // an older server does not include it in /device.
                if (pulse && !result.version[0])
                    std::memcpy(result.version,probe.version,sizeof(result.version));
            }
            Lock lock(link.mutex);
            // An interrupted background probe must not invalidate the last
            // good state or report a fresh heartbeat without a server reply.
            if (voice_priority() && probe.usable() && !result.usable() &&
                result.result!=Check::Auth && result.result!=Check::Unconfigured) {
                next_check=now_ms()+3000;
                link.checking=heartbeat_busy=false;
                if (boosted) esp_pm_lock_release(fast);
                continue;
            }
            checked_at=now_ms();
            if (pulse) result.idle_s=probe.idle_s;
            else {
                last_full_check_ms=result.elapsed_ms;
                last_full_connections=result.connections;
            }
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
            {
                std::lock_guard<std::mutex> clock(control_mutex);
                control_dedup_clear(control_dedup);
            }
            run_socket(link,uri,headers,online,&control_hooks);
            control_reset_for_connection();
            set_voice_priority(false);
            Lock lock(link.mutex);
            const auto fault=link.call.failure();
            if (!link.call.busy() && (fault==Failure::Connect || fault==Failure::Lost)) {
                probe.result=Check::Network;
                next_check=now_ms()+10000;
            } else {
                // The server already refreshes presence during and at the
                // end of a call. Leave a short window for the next press.
                next_check=now_ms()+(probe.usable()?5000:0);
            }
        }
        if (boosted) esp_pm_lock_release(fast);
        if (online()) {
            bool idle;
            {
                Lock lock(link.mutex);
                idle=!link.call.busy() && !press_after_resume && !link.checking && !maintaining && !portal_mode;
            }
            apply_wifi_ps(idle?WifiPs::MinModem:WifiPs::None);
        }
        uint32_t wait=200;
        {
            Lock lock(link.mutex);
            if (!portal_mode && !maintaining && worker_ready) {
                if (link.checking) wait=0;
                else if (online() && link.call.pending()) wait=link.call.retry_in(now_ms());
                else if (online()) {
                    const auto now=now_ms();
                    const int32_t left=int32_t(next_check)-int32_t(now);
                    wait=left<=0?0:uint32_t(left);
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

int control_initialize(int legacy_volume_raw) {
    if (!control_ready) {
        ControlPreferences loaded{};
        bool exists=false;
        const bool ok=prefs_load(loaded,exists);
        {
            std::lock_guard<std::mutex> lock(control_mutex);
            control_init(control_state,ok?&loaded:nullptr,legacy_volume_raw,now_ms());
            control_dedup_clear(control_dedup);
            control_ready=true;
        }
        if (!control_queue) control_queue=xQueueCreate(4,sizeof(QueuedControl));
        if (!result_queue) result_queue=xQueueCreate(3,sizeof(ResultMessage));
        if (!http_done) http_done=xSemaphoreCreateBinary();
        if (control_queue) xTaskCreate(control_worker,"control",5120,nullptr,4,nullptr);
        ESP_LOGI("control","initialized volume_raw=%d muted=%d saved=%d",
                 control_effective_volume_raw(control_state),int(control_state.muted),
                 int(ok && exists));
    }
    std::lock_guard<std::mutex> lock(control_mutex);
    return control_effective_volume_raw(control_state);
}

void control_snapshot(ControlStatus& out) {
    out=ControlStatus{};
    std::lock_guard<std::mutex> lock(control_mutex);
    if (!control_ready) {
        out.brightness=50;
        out.dim_s=60;
        out.captions=true;
        return;
    }
    fill_control_status(control_state,out);
}

bool control_http(const char* body,size_t length,char* out,size_t capacity,int* status) {
    if (status) *status=400;
    if (!body || !length || length>1024 || !out || capacity<2) return false;
    if (!control_ready || !control_queue) {
        if (status) *status=503;
        return false;
    }
    // Reject control while provisioning/maintenance is active, and while a
    // spoken conversation owns the audio/UI state.
    if (portal_mode || maintaining) {
        if (status) *status=409;
        return false;
    }
    {
        Lock lock(link.mutex);
        if (link.call.busy()) {
            if (status) *status=409;
            return false;
        }
    }
    if (http_inflight.exchange(true)) {
        if (status) *status=409;
        return false;
    }
    ControlCommand cmd{};
    if (!parse_http_control_command(body,length,now_ms(),cmd)) {
        http_inflight=false;
        if (status) *status=400;
        return false;
    }
    if (!control_queue || !http_done) {
        http_inflight=false;
        if (status) *status=503;
        return false;
    }
    cmd.epoch=kHttpEpoch;
    cmd.received_ms=now_ms();
    xSemaphoreTake(http_done,0);
    QueuedControl item{};
    item.cmd=cmd;
    if (xQueueSend(control_queue,&item,pdMS_TO_TICKS(100))!=pdTRUE) {
        http_inflight=false;
        if (status) *status=409;
        return false;
    }
    if (xSemaphoreTake(http_done,pdMS_TO_TICKS(1300))!=pdTRUE) {
        http_inflight=false;
        if (status) *status=504;
        return false;
    }
    int code=500;
    {
        std::lock_guard<std::mutex> lock(control_mutex);
        const size_t len=std::strlen(http_result);
        const size_t copy=len<capacity-1?len:capacity-1;
        std::memcpy(out,http_result,copy);
        out[copy]=0;
        code=http_status_code;
    }
    http_inflight=false;
    if (status) *status=code;
    return true;
}

void control_user_wake() {
    ControlState before{},after{};
    bool changed=false;
    {
        std::lock_guard<std::mutex> lock(control_mutex);
        if (!control_ready) return;
        before=control_state;
        if (control_state.manual_off) {
            control_state.manual_off=false;
            ++control_state.revision;
            if (!control_state.revision) control_state.revision=1;
            changed=true;
        }
        if (control_state.scene==ControlScene::Sleep) {
            control_wake(control_state,now_ms());
            changed=true;
        }
        after=control_state;
    }
    if (changed) apply_hardware_if_needed(before,after);
}

bool control_take_page_request(PageInfo& out) {
    std::lock_guard<std::mutex> lock(page_mutex);
    if (!has_pending_page) return false;
    out=pending_page;
    pending_page=PageInfo{};
    has_pending_page=false;
    return true;
}

void control_note_dimmed(bool dimmed) {
    std::lock_guard<std::mutex> lock(control_mutex);
    if (control_ready) control_state.dimmed=dimmed;
}

bool start_audio_workers(const Settings& cfg,bool sound) {
    if (!control_ready) control_initialize(cfg.volume);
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
        set_voice_priority(true);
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
    if (enter && (maintaining || link.checking || heartbeat_busy || press_after_resume || link.call.busy())) return false;
    maintaining=enter;
    if (!enter) notify_network();
    return true;
}
bool request_check() {
    Lock lock(link.mutex);
    if (!worker_ready || portal_mode || maintaining || heartbeat_busy || link.checking || press_after_resume || link.call.busy()) return false;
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
    d.full_check_ms=last_full_check_ms;
    d.full_connections=last_full_connections;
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
    view.mic_ready=audio_open && !audio_fault && link.call.mic_ready();
    view.level=view.mic_ready?peak_level:0;
    peak_level=0;
    view.played_ms=session.played_ms();
    // "请说" and "识别中" must match the microphone: Recognize means the
    // utterance was committed and upload has already stopped.
    view.recognizing=session.recognizing();
    view.notice=session.notice();
    view.notice_error=session.notice_error();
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
