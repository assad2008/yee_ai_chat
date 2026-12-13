#include "admin.hpp"
#include "oled.hpp"
#include "voice.hpp"
#include "wifi.hpp"
#include "xmini.hpp"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_timer.h"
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

void home(uint32_t now,bool show_device,int volume) {
    static VoiceDisplay voice;
    static auto previous=View::Boot;
    static uint32_t since=0,signal_at=0;
    static int rssi=0;
    static uint8_t level=0;
    snapshot(voice);
    const auto& d=voice.state;
    ui::Screen s;
    s.online=online();
    s.view=ui::choose_view(d,s.online,show_device);
    s.now=now;
    if (s.view!=previous) {
        since=now;
        previous=s.view;
        level=0;
    }
    s.elapsed=now-since;
    s.dim=s.view==View::Clock && s.elapsed>=60000;
    s.repeat=d.repeat;
    s.volume=uint8_t(volume);
    s.error=!s.online?Failure::Offline:!d.ready?(configured?Failure::Codec:Failure::Setup):d.error;
    s.played_ms=voice.played_ms;
    s.buffering=d.phase==Phase::Buffer;
    s.caption=voice.caption;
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
    if (boot_shortcut()) portal();

    Settings cfg;
    bool ready=false;
    if (load("pending",cfg)) {
        show(View::Trial);
        // Consume this one-shot trial before touching Wi-Fi. Power loss restores active.
        if (!discard()) { show(View::StorageError); return; }
        ready=connect(cfg);
        if (ready) {
            if (!promote(cfg)) { show(View::StorageError); return; }
        } else {
            show(View::Rollback);
            wait_ms(1200);
        }
    }
    if (!ready && load("active",cfg)) {
        show(View::Join);
        ready=connect(cfg);
    }
    if (!ready) portal();
    configured=service_ready(cfg);
    bool sound=false;
    if (configured) {
        show(View::Check);
        sound=start_audio_workers(cfg,xmini::codec_open(board,cfg.volume));
    }
    uint32_t show_since=now_ms(),show_for=0,down_at=0,down_at_network=0,paint=now_ms()-500;
    bool down=false;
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
        if (xmini::key_pressed()) {
            if (!down) { down=true; down_at=now; }
            if (now-down_at>=3000) {
                stop_voice();
                wait_ms(150);
                portal();
            }
        } else if (down) {
            down=false;
            const auto held=now-down_at;
            if (held>=1000) { show_since=now; show_for=60000; }
            else if (held>=35 && sound) { show_for=0; toggle_voice(); }
            paint=now-200;
        }
        if (now-paint>=200) {
            if (now-show_since>=show_for) show_for=0;
            home(now,show_for!=0,cfg.volume);
            paint=now;
        }
        wait_ms(15);
    }
}
