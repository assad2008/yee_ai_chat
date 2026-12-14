#include "admin.hpp"
#include "oled.hpp"
#include "voice.hpp"
#include "wifi.hpp"
#include "xmini.hpp"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_pm.h"
#include "esp_sleep.h"
#include "driver/gpio.h"
#include "nvs_flash.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <ctime>

namespace {
using namespace yee;
using ui::View;
uint32_t now_ms() { return uint32_t(esp_timer_get_time()/1000); }
void wait_ms(unsigned ms) { vTaskDelay(pdMS_TO_TICKS(ms)); }
bool configured=false;

// Display policy: desktop clock.  Dim after 60 s and keep the clock visible;
// auto-off is intentionally disabled so the device can double as a clock.
constexpr uint32_t kDimAfterMs=60000;
uint32_t active_at=0;
Failure last_error=Failure::None;

void wake_display(uint32_t now) {
    active_at=now;
}

TaskHandle_t ui_task=nullptr;
volatile bool screen_dirty=false;
bool key_wake=false;
volatile bool key_pending=false;
volatile uint32_t key_at=0;
void IRAM_ATTR key_isr(void*) {
    // Keep a held BOOT from producing a low-level interrupt storm.  The main
    // task re-arms the pin after the release is handled.
    key_at=now_ms();
    key_pending=true;
    gpio_intr_disable(xmini::boot);
    BaseType_t higher=pdFALSE;
    if (ui_task) vTaskNotifyGiveFromISR(ui_task,&higher);
    if (higher) portYIELD_FROM_ISR();
}
bool install_key_wake() {
    esp_err_t err=gpio_install_isr_service(0);
    if (err!=ESP_OK && err!=ESP_ERR_INVALID_STATE) return false;
    if (gpio_isr_handler_add(xmini::boot,key_isr,nullptr)!=ESP_OK) return false;
    if (gpio_wakeup_enable(xmini::boot,GPIO_INTR_LOW_LEVEL)!=ESP_OK) return false;
    if (esp_sleep_enable_gpio_wakeup()!=ESP_OK) return false;
    return true;
}
void rearm_key() {
    if (!key_wake) return;
    gpio_wakeup_enable(xmini::boot,GPIO_INTR_LOW_LEVEL);
    gpio_intr_enable(xmini::boot);
}
void power_init(bool wake_ok) {
    esp_pm_config_t cfg{};
    cfg.max_freq_mhz=160;
    cfg.min_freq_mhz=40;
    cfg.light_sleep_enable=wake_ok;
    esp_err_t err=esp_pm_configure(&cfg);
    if (err!=ESP_OK) {
        cfg.min_freq_mhz=80;
        err=esp_pm_configure(&cfg);
    }
    if (err!=ESP_OK) {
        cfg.light_sleep_enable=false;
        err=esp_pm_configure(&cfg);
    }
    ESP_LOGI("power","pm=%s min=%d light_sleep=%d",esp_err_to_name(err),
             int(cfg.min_freq_mhz),int(cfg.light_sleep_enable));
}

void show(View view) {
    ui::Screen s;
    s.view=view;
    s.now=now_ms();
    present(s);
}

void portal() {
    char ap[18], pass[9];
    std::snprintf(ap,sizeof(ap),"YEEAI-%04X",unsigned(esp_random()&65535));
    std::snprintf(pass,sizeof(pass),"%08u",unsigned(esp_random()%100000000u));
    start_ap(ap,pass);
    enable_config();
    const uint32_t start=now_ms();
    bool connected=false,second=false,dirty=true,armed=false;
    unsigned held=0;
    while (!restart_requested() && now_ms()-start<600000) {
        const bool client=portal_connected();
        if (client!=connected) {
            connected=second=client;
            dirty=true;
        }
        // Ignore the release of the long press used to enter setup.
        if (xmini::key_pressed()) {
            if (armed && held<2) ++held;
        } else {
            if (held>=2) { second=!second; dirty=true; }
            held=0;
            armed=true;
        }
        if (dirty) {
            ui::Screen s;
            s.view=second?View::Setup:View::Hotspot;
            s.primary=second?"192.168.4.1":ap;
            s.secondary=second?admin_name():pass;
            present(s);
            dirty=false;
        }
        wait_ms(20);
    }
    if (restart_requested()) show(View::Saved);
    wait_ms(700);
    esp_restart();
}
bool boot_shortcut() {
    show(View::Boot);
    for (int i=0;i<150;++i) {
        if (xmini::key_pressed()) {
            wait_ms(40);
            if (xmini::key_pressed()) return true;
        }
        wait_ms(20);
    }
    return false;
}
// Saved Wi-Fi failed to connect: keep the reason on screen and wait for a
// short press instead of dropping straight into the AP provisioning portal.
void await_setup() {
    uint32_t down_at=0, paint=0;
    bool down=false;
    for (;;) {
        const uint32_t now=now_ms();
        // Repaint periodically so the status animation runs and a transient
        // display transfer failure is retried.
        if (now-paint>=500) {
            show(View::NoNetwork);
            paint=now;
        }
        if (xmini::key_pressed()) {
            if (!down) {
                down=true;
                down_at=now;
            }
        } else if (down) {
            down=false;
            if (now-down_at>=35) return;
        }
        wait_ms(15);
    }
}

void home(uint32_t now,bool show_device,int volume) {
    static VoiceDisplay voice;
    static auto previous=View::Boot;
    static uint32_t since=0,signal_at=0;
    static int rssi=0;
    static uint8_t level=0;
    snapshot(voice);
    const auto& d=voice.state;
    const bool session=d.pending ||
        (d.phase!=Phase::Idle && d.phase!=Phase::Closed && d.phase!=Phase::Fault);
    const bool online_now=online();
    const Failure effective=!online_now?Failure::Offline:
        !d.ready?(configured?Failure::Codec:Failure::Setup):d.error;
    // A new fault resets the idle timer so the reason is readable; the panel
    // itself is never blanked in this profile.
    if (effective!=last_error) {
        if (effective!=Failure::None) wake_display(now);
        last_error=effective;
    }
    if (session) wake_display(now);
    ui::Screen s;
    s.online=online_now;
    s.view=ui::choose_view(d,s.online,show_device);
    s.now=now;
    if (s.view!=previous) {
        since=now;
        previous=s.view;
        level=0;
    }
    s.elapsed=now-since;
    s.dim=!session && !show_device && now-active_at>=kDimAfterMs;
    s.repeat=d.repeat;
    s.volume=uint8_t(volume);
    s.error=effective;
    s.played_ms=voice.played_ms;
    s.buffering=d.phase==Phase::Buffer;
    s.caption=voice.caption;
    s.recognizing=voice.recognizing;
    s.notice=voice.notice;
    // Peak hold with a short release. No invented signal during silence.
    if (s.view==View::Listen) {
        level=uint8_t(std::max<int>(voice.level,level-3));
        s.level=level;
    }
    if (!s.online) rssi=0;
    else if (!rssi || now-signal_at>=5000) {
        rssi=wifi_signal();
        signal_at=now;
    }
    s.rssi=rssi;
    char ip[24]{};
    if (s.view==View::Device || s.view==View::AgentSetup) {
        s.check=d.service.result;
        s.configured=configured;
        ip_address(ip,sizeof(ip));
        s.primary=ip;
        s.secondary=admin_name();
    }
    if (s.view==View::Clock) {
        const time_t utc=std::time(nullptr);
        tm local{};
        if (utc>=1700000000 && localtime_r(&utc,&local)) {
            s.month=local.tm_mon+1;
            s.day=local.tm_mday;
            s.weekday=local.tm_wday;
            s.hour=local.tm_hour;
            s.minute=local.tm_min;
        }
    }
    present(s);
}
}  // namespace

namespace yee {
void notify_screen() {
    // Called from the audio/socket tasks; the flag survives a coalesced
    // notification so a boundary is never lost between wakes.
    screen_dirty=true;
    if (ui_task) xTaskNotifyGive(ui_task);
}
}

extern "C" void app_main() {
    static xmini::Board board;
    if (!xmini::init(board) || !open_screen(board.oled)) {
        ESP_LOGE("app","Board check failed or display unavailable. Check board identity.");
        return;
    }
    if (nvs_flash_init()!=ESP_OK) {
        show(View::StorageError);
        return;
    }
    setenv("TZ","CST-8",1);
    tzset();
    network_init();
    if (!serve(diagnostics,request_check,set_maintenance)) { show(View::WebError); return; }

    // Load saved credentials before drawing anything: a configured device must
    // go straight to "connecting", never show the press-for-setup welcome page.
    Settings cfg,pending_cfg,saved_cfg;
    const bool retry_network=load("pending",pending_cfg);
    const bool saved_network=load("active",saved_cfg);
    if (!retry_network && !saved_network) {
        boot_shortcut();
        portal();
    }
    ui_task=xTaskGetCurrentTaskHandle();
    key_wake=install_key_wake();
    power_init(key_wake);

    bool ready=false;
    if (retry_network) {
        show(View::Trial);
        // Consume this one-shot trial before touching Wi-Fi. Power loss restores active.
        if (!discard()) { show(View::StorageError); return; }
        cfg=pending_cfg;
        ready=connect(cfg);
        if (ready) {
            if (!promote(cfg)) { show(View::StorageError); return; }
        } else {
            show(View::Rollback);
            wait_ms(1200);
        }
    }
    if (!ready && saved_network) {
        show(View::Join);
        cfg=saved_cfg;
        ready=connect(cfg);
    }
    if (!ready) {
        // Wi-Fi or the connection test failed.  Prompt for provisioning and
        // only start the hotspot after the user short-presses BOOT.
        await_setup();
        portal();
    }
    configured=service_ready(cfg);
    bool sound=false;
    if (configured) {
        show(View::Check);
        sound=start_audio_workers(cfg,xmini::codec_open(board,cfg.volume));
    }
    uint32_t show_since=now_ms(),show_for=0,down_at=0,down_at_network=0,paint=now_ms()-500;
    bool down=false;
    active_at=now_ms();
    for (;;) {
        if (restart_requested()) { wait_ms(500); esp_restart(); }
        const auto now=now_ms();
        if (online()) down_at_network=0;
        else {
            if (!down_at_network) down_at_network=now;
            if (retry_exhausted() || now-down_at_network>=30000) {
                stop_voice();
                portal();
            }
        }
        if (key_pending) {
            key_pending=false;
            const uint32_t at=key_at;
            if (xmini::key_pressed()) {
                if (!down) {
                    down=true;
                    down_at=at;
                    wake_display(now);
                    paint=now-200;
                    if (key_wake) gpio_intr_disable(xmini::boot);
                }
            } else if (!down) {
                // The tap finished while the task was waking from light sleep.
                // Reconstruct the press duration from the ISR timestamp.
                wake_display(now);
                const auto held=now-at;
                if (held>=1000) {
                    show_since=now;
                    show_for=60000;
                } else if (held>=35 && sound) {
                    show_for=0;
                    toggle_voice();
                }
                rearm_key();
                paint=now-200;
            }
        }
        if (xmini::key_pressed()) {
            if (!down) {
                down=true;
                down_at=now;
                // Any physical press wakes the panel immediately, including
                // while a session is already running.
                wake_display(now);
                paint=now-200;
                if (key_wake) gpio_intr_disable(xmini::boot);
            }
            if (now-down_at>=3000) {
                stop_voice();
                wait_ms(150);
                portal();
            }
        } else if (down) {
            down=false;
            rearm_key();
            const auto held=now-down_at;
            if (held>=1000) {
                wake_display(now);
                show_since=now;
                show_for=60000;
            } else if (held>=35 && sound) {
                wake_display(now);
                show_for=0;
                toggle_voice();
            }
            paint=now-200;
        }
        if (screen_dirty) {
            screen_dirty=false;
            paint=now-200; // repaint this iteration for the state boundary
        }
        if (now-paint>=200) {
            if (show_for && now-show_since>=show_for) {
                // The device page gets its full minute; the same interaction
                // timestamp then makes it dim immediately instead of blanking.
                show_for=0;
            }
            home(now,show_for!=0,cfg.volume);
            paint=now;
        }
        uint32_t wait=200;
        if (down) wait=15;
        else if (show_for) wait=200;
        else if (now-active_at>=kDimAfterMs) wait=1000;
        ulTaskNotifyTake(pdTRUE,pdMS_TO_TICKS(wait));
    }
}
