#include "wifi.hpp"
#include "esp_wifi.h"
#include "esp_system.h"
#include "esp_event.h"
#include "esp_netif_sntp.h"
#include "esp_timer.h"
#include "esp_random.h"
#include <memory>
#include <new>
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include <atomic>
#include <cstring>
#include <cstdio>

namespace yee {
static esp_netif_t* sta;
static EventGroupHandle_t events;
static esp_timer_handle_t timer;
static std::atomic<bool> reconnect{false}, ap_client{false};
static std::atomic<int> current_ps{int(WIFI_PS_NONE)};
bool portal_connected() { return ap_client.load(); }
static std::atomic<unsigned> failures{0}, reason{0};
static void schedule_retry() {
    if (!reconnect || online()) return;
    static constexpr uint32_t wait[]={1,2,4};
    auto n=failures.load();
    esp_timer_stop(timer);
    if (n>=3) {
        xEventGroupSetBits(events,4);
        return;
    }
    failures=n+1;
    esp_timer_start_once(timer,wait[n]*1000000ULL+esp_random()%250000);
}
static void retry(void*) {
    if (reconnect && !online() && esp_wifi_connect()!=ESP_OK) schedule_retry();
}
static void event(void*, esp_event_base_t base, int32_t id, void* data) {
    if (base==WIFI_EVENT && id==WIFI_EVENT_AP_STACONNECTED) {
        ap_client=true;
    } else if (base==WIFI_EVENT && id==WIFI_EVENT_AP_STADISCONNECTED) {
        ap_client=false;
    } else if (base==IP_EVENT && id==IP_EVENT_STA_GOT_IP) {
        if (!reconnect) return;
        failures=0;
        reason=0;
        xEventGroupClearBits(events,4);
        esp_timer_stop(timer);
        xEventGroupSetBits(events,1);
    } else if (base==IP_EVENT && id==IP_EVENT_STA_LOST_IP) {
        if (online() && reconnect) {
            xEventGroupClearBits(events,1);
            if (esp_wifi_disconnect()!=ESP_OK) schedule_retry();
        }
    } else if (base==WIFI_EVENT && id==WIFI_EVENT_STA_DISCONNECTED) {
        xEventGroupClearBits(events,1);
        if (reconnect && data) reason=static_cast<wifi_event_sta_disconnected_t*>(data)->reason;
        schedule_retry();
    } else if (base==WIFI_EVENT && id==WIFI_EVENT_STA_STOP) {
        xEventGroupClearBits(events,1);
        xEventGroupSetBits(events,2);
    }
}
void network_init() {
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    events=xEventGroupCreate();
    sta=esp_netif_create_default_wifi_sta();
    auto* ap=esp_netif_create_default_wifi_ap();
    if (!events || !sta || !ap) abort();
    esp_timer_create_args_t args{};
    args.callback=retry;
    args.name="sta_retry";
    ESP_ERROR_CHECK(esp_timer_create(&args,&timer));
    wifi_init_config_t init=WIFI_INIT_CONFIG_DEFAULT();
    init.nvs_enable=0;
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT,ESP_EVENT_ANY_ID,event,nullptr));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT,ESP_EVENT_ANY_ID,event,nullptr));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
}
bool apply_wifi_ps(WifiPs mode) {
    const wifi_ps_type_t target=mode==WifiPs::MinModem?WIFI_PS_MIN_MODEM:WIFI_PS_NONE;
    // set_ps is cheap, but the worker calls this every 20 ms.  Skip the driver
    // round trip while the requested mode is already the confirmed one.
    if (current_ps.load()==int(target)) return true;
    wifi_ps_type_t actual=WIFI_PS_NONE;
    if (esp_wifi_get_ps(&actual)!=ESP_OK) return false;
    if (actual!=target) {
        if (esp_wifi_set_ps(target)!=ESP_OK) return false;
        if (esp_wifi_get_ps(&actual)!=ESP_OK || actual!=target) return false;
    }
    current_ps.store(int(actual));
    return true;
}
WifiPs wifi_ps() {
    return current_ps.load()==int(WIFI_PS_MIN_MODEM)?WifiPs::MinModem:WifiPs::None;
}
unsigned wifi_failures() { return failures.load(); }
bool retry_exhausted() { return (xEventGroupGetBits(events)&4)!=0; }
bool online() { return (xEventGroupGetBits(events)&1)!=0; }
void ip_address(char* buf, size_t n) {
    esp_netif_ip_info_t info{};
    esp_netif_get_ip_info(sta,&info);
    std::snprintf(buf,n,IPSTR,IP2STR(&info.ip));
}
static bool started=false;
static bool stop_station() {
    reconnect=false;
    esp_timer_stop(timer);
    if (!started) return true;
    xEventGroupClearBits(events,3);
    if (esp_wifi_stop()!=ESP_OK) return false;
    if (!(xEventGroupWaitBits(events,2,pdTRUE,pdFALSE,pdMS_TO_TICKS(2000))&2)) return false;
    started=false;
    // A stopped/restarted STA may fall back to its default PS mode.  Force the
    // next apply_wifi_ps() call to read the driver instead of trusting the cache.
    current_ps.store(-1);
    return true;
}
bool connect(const Settings& cfg) {
    // Drain STOP before changing credentials so late events cannot promote another network.
    if (!stop_station()) return false;
    xEventGroupClearBits(events,5);
    failures=0;
    wifi_config_t wifi{};
    std::memcpy(wifi.sta.ssid,cfg.ssid,std::strlen(cfg.ssid));
    std::memcpy(wifi.sta.password,cfg.pass,std::strlen(cfg.pass));
    wifi.sta.threshold.authmode=WIFI_AUTH_WPA2_PSK;
    if (esp_wifi_set_config(WIFI_IF_STA,&wifi)!=ESP_OK) return false;
    if (esp_wifi_start()!=ESP_OK) return false;
    started=true;
    // Start a conversation at full performance.  The network worker switches
    // to MIN_MODEM once the link is idle; see apply_wifi_ps().
    current_ps.store(-1);
    apply_wifi_ps(WifiPs::None);
    reconnect=true;
    if (esp_wifi_connect()!=ESP_OK) schedule_retry();
    bool ok=xEventGroupWaitBits(events,5,pdFALSE,pdFALSE,pdMS_TO_TICKS(30000))&1;
    if (!ok) stop_station();
    if (ok) {
        esp_sntp_config_t time_cfg=ESP_NETIF_SNTP_DEFAULT_CONFIG("ntp.aliyun.com");
        ESP_ERROR_CHECK(esp_netif_sntp_init(&time_cfg));
    }
    return ok;
}
void start_ap(const char* ssid, const char* pass) {
    ap_client=false;
    if (!stop_station()) { esp_restart(); return; }
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_APSTA));
    wifi_config_t ap{};
    std::snprintf(reinterpret_cast<char*>(ap.ap.ssid),sizeof(ap.ap.ssid),"%s",ssid);
    std::snprintf(reinterpret_cast<char*>(ap.ap.password),sizeof(ap.ap.password),"%s",pass);
    ap.ap.authmode=WIFI_AUTH_WPA2_PSK;
    ap.ap.channel=1;
    ap.ap.max_connection=1;
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_AP,&ap));
    ESP_ERROR_CHECK(esp_wifi_start());
    // AP provisioning is interactive; keep the STA awake for fast page loads.
    current_ps.store(-1);
    apply_wifi_ps(WifiPs::None);
}
unsigned wifi_reason() { return reason.load(); }
int wifi_signal() {
    wifi_ap_record_t ap{};
    return online() && esp_wifi_sta_get_ap_info(&ap)==ESP_OK ? ap.rssi : 0;
}
int scan_wifi(AccessPoint* output,size_t limit) {
    wifi_mode_t mode;
    if (esp_wifi_get_mode(&mode)!=ESP_OK || (mode!=WIFI_MODE_APSTA && mode!=WIFI_MODE_STA)) return -1;
    uint16_t count=16;
    std::unique_ptr<wifi_ap_record_t[]> records(new(std::nothrow) wifi_ap_record_t[count]);
    if (!records) return -1;
    wifi_scan_config_t cfg{};
    cfg.scan_time.active.min=40;
    cfg.scan_time.active.max=100;
    if (esp_wifi_scan_start(&cfg,true)!=ESP_OK) return -1;
    if (esp_wifi_scan_get_ap_records(&count,records.get())!=ESP_OK) {
        esp_wifi_clear_ap_list();
        return -1;
    }
    size_t used=0;
    for (size_t i=0;i<count && used<limit;++i) {
        const auto& ap=records[i];
        const auto* ssid=reinterpret_cast<const char*>(ap.ssid);
        if (!*ssid || ap.authmode==WIFI_AUTH_OPEN || ap.authmode==WIFI_AUTH_WEP) continue;
        size_t j=0;
        while (j<used && std::strcmp(output[j].ssid,ssid)) ++j;
        if (j!=used) continue;
        std::snprintf(output[used].ssid,sizeof(output[used].ssid),"%s",ssid);
        output[used++].rssi=ap.rssi;
    }
    return int(used);
}
}  // namespace yee
