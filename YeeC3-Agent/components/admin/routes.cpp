#include "admin.hpp"
#include "wifi.hpp"
#include "endpoint.hpp"
#include "probe.hpp"
#include "esp_random.h"
#include "esp_flash.h"
#include "esp_app_desc.h"
#include "esp_mac.h"
#include "esp_chip_info.h"
#include <new>
#include "esp_heap_caps.h"
#include <ctime>
#include "settings.hpp"
#include "cJSON.h"
#include "xmini.hpp"
#include "esp_http_server.h"
#include "esp_timer.h"
#include "esp_system.h"
#include <atomic>
#include <cstring>
#include <cstdint>
#include <memory>
#include <cstdio>

namespace yee {
extern const char index_html[] asm("_binary_index_html_start");
struct Login {
    char id[33]{};
    int64_t expires=0;
};
static Login sessions[3];
static bool (*maintenance)(bool);
struct Maintenance {
    bool active=maintenance(true);
    ~Maintenance() { if (active) maintenance(false); }
};
static constexpr const char admin_account[]="admin";
static constexpr const char admin_password[]="admin123654!";
static std::atomic<bool> reboot{false}, editable{false};
static Diagnostics (*read_status)();
static bool (*begin_check)();
static bool (*control_action)(const char*,size_t,char*,size_t,int*);
static void (*control_info)(ControlStatus*);
static unsigned failures=0;
static int64_t blocked_until=0;
static esp_err_t respond(httpd_req_t* r,const char* status,const char* json) {
    httpd_resp_set_status(r,status);
    httpd_resp_set_type(r,"application/json; charset=utf-8");
    httpd_resp_set_hdr(r,"Cache-Control","no-store");
    return httpd_resp_sendstr(r,json);
}
static esp_err_t page(httpd_req_t* r) {
    httpd_resp_set_hdr(r,"Cache-Control","no-store");
    httpd_resp_set_hdr(r,"X-Frame-Options","DENY");
    httpd_resp_set_type(r,"text/html; charset=utf-8");
    return httpd_resp_sendstr(r,index_html);
}
static bool same_text(const char* a,const char* b) {
    const size_t n=std::strlen(a);
    if (n!=std::strlen(b)) return false;
    unsigned diff=0;
    for (size_t i=0;i<n;++i) diff|=unsigned(uint8_t(a[i])^uint8_t(b[i]));
    return diff==0;
}
static Login* session(httpd_req_t* r) {
    char id[33]{};
    if (httpd_req_get_hdr_value_str(r,"X-Yee-Session",id,sizeof(id))!=ESP_OK || !id[0]) return nullptr;
    const auto now=esp_timer_get_time();
    for (auto& entry:sessions)
        if (entry.expires>now && same_text(entry.id,id)) return &entry;
    return nullptr;
}
static bool authorized(httpd_req_t* r) { return session(r)!=nullptr; }
// Only a device with no saved configuration may be provisioned without login.
static bool first_setup() {
    if (!editable.load()) return false;
    Settings saved;
    return !load("active",saved);
}
static esp_err_t denied(httpd_req_t* r) {
    return respond(r,"401 Unauthorized",R"({"error":"登录已失效，请重新登录"})");
}
static esp_err_t login(httpd_req_t* r) {
    const auto now=esp_timer_get_time();
    if (now<blocked_until)
        return respond(r,"429 Too Many Requests",R"({"error":"尝试过于频繁，请在 30 秒后重试"})");
    char user[24]{},pass[72]{};
    if (httpd_req_get_hdr_value_str(r,"X-Yee-User",user,sizeof(user))!=ESP_OK ||
        httpd_req_get_hdr_value_str(r,"X-Yee-Pass",pass,sizeof(pass))!=ESP_OK ||
        !same_text(user,admin_account) || !same_text(pass,admin_password)) {
        if (++failures>=5) { blocked_until=now+30000000; failures=0; }
        return respond(r,"403 Forbidden",R"({"error":"管理账号或密码错误"})");
    }
    failures=0;
    Login* slot=&sessions[0];
    for (auto& entry:sessions) if (entry.expires<slot->expires) slot=&entry;
    uint8_t random[16];
    esp_fill_random(random,sizeof(random));
    for (unsigned i=0;i<sizeof(random);++i)
        std::snprintf(slot->id+2*i,3,"%02x",unsigned(random[i]));
    slot->expires=now+3600000000LL;
    char body[64];
    std::snprintf(body,sizeof(body),R"({"session":"%.32s"})",slot->id);
    return respond(r,"200 OK",body);
}
static esp_err_t logout(httpd_req_t* r) {
    if (auto* current=session(r)) *current=Login{};
    return respond(r,"200 OK","{}");
}
static esp_err_t portal_status(httpd_req_t* r) {
    if (!first_setup())
        return respond(r,"403 Forbidden",R"({"error":"当前不在首次配网模式"})");
    return respond(r,"200 OK",R"({"provisioning":true})");
}
static esp_err_t factory(httpd_req_t* r) {
    if (!authorized(r)) return denied(r);
    if (r->content_len) return respond(r,"400 Bad Request","{}");
    if (reboot.load())
        return respond(r,"409 Conflict",R"({"error":"设备正在重启，请稍后刷新"})");
    Maintenance guard;
    if (!guard.active)
        return respond(r,"409 Conflict",R"({"error":"设备正忙，请在待机时恢复出厂设置"})");
    if (!factory_reset())
        return respond(r,"500 Internal Server Error",R"({"error":"清除配置失败，请重试"})");
    auto err=respond(r,"202 Accepted",R"({"reset":true})");
    reboot=true;
    return err;
}
static esp_err_t status(httpd_req_t* r) {
    // First-time setup: status is readable from the device's own AP so the
    // provisioning page can open without an admin login.
    if (!authorized(r) && !first_setup()) return denied(r);
    const auto d=read_status();
    const auto& s=d.service;
    const auto& a=d.audio;
    std::unique_ptr<cJSON,decltype(&cJSON_Delete)> obj(cJSON_CreateObject(),cJSON_Delete);
    auto* root=obj.get();
    if (!root) return respond(r,"503 Unavailable","{}");
    auto num=[&](const char* key,double value){ cJSON_AddNumberToObject(root,key,value); };
    auto flag=[&](const char* key,bool value){ cJSON_AddBoolToObject(root,key,value); };
    auto str=[&](const char* key,const char* value){ cJSON_AddStringToObject(root,key,value); };
    str("board","Xmini-C3");
    flag("provisioning",editable.load());
    flag("can_net",(editable.load() || online()) && !reboot.load());
    flag("busy",d.maintenance);
    flag("heartbeat",s.heartbeat);
    num("checked_ago",d.checked_ago);
    num("wifi_failures",wifi_failures());
    char addr[24]{};
    if (online()) ip_address(addr,sizeof(addr));
    str("ip",editable.load()?"192.168.4.1":addr);
    const auto* app=esp_app_get_description();
    str("version",app->version);
    str("agent_version",s.version);
    str("idf",app->idf_ver);
    uint32_t flash=0;
    if (esp_flash_get_physical_size(nullptr,&flash)==ESP_OK) num("flash",flash);
    esp_chip_info_t chip{};
    esp_chip_info(&chip);
    num("revision",chip.revision);
    num("cores",chip.cores);
    uint8_t mac[6]{};
    if (esp_read_mac(mac,ESP_MAC_WIFI_STA)==ESP_OK) {
        char id[18];
        std::snprintf(id,sizeof(id),"%02X:%02X:%02X:%02X:%02X:%02X",
                      mac[0],mac[1],mac[2],mac[3],mac[4],mac[5]);
        str("mac",id);
    }
    flag("can_service",!editable.load() && online() && !reboot.load());
    flag("online",online());
    flag("clock",std::time(nullptr)>=1700000000);
    flag("audio",d.ready);
    flag("audio_open",d.audio_open);
    flag("audio_fault",d.audio_fault);
    num("rssi",wifi_signal());
    str("wifi_ps",wifi_ps()==WifiPs::MinModem?"min_modem":"none");
    num("wifi_reason",wifi_reason());
    num("heap",esp_get_free_heap_size());
    num("heap_min",esp_get_minimum_free_heap_size());
    num("largest",heap_caps_get_largest_free_block(MALLOC_CAP_8BIT));
    num("uptime_s",esp_timer_get_time()/1000000);
    str("phase",d.pending?"RECONNECTING":name(d.phase));
    str("failure",label(d.error));
    num("retries",d.retries);
    num("turns",a.turns);
    num("frames",a.received);
    num("gaps",a.gaps);
    num("crc",a.crc_errors);
    num("underruns",a.underruns);
    num("down_drops",a.dropped);
    num("gap_ms",a.gap_ms);
    num("max_gap_ms",a.max_gap_ms);
    num("resume_water",a.resume_water);
    num("recognize_ms",a.recognize_ms);
    num("buffered",d.buffered);
    num("high_water",a.high_water);
    num("tail_ms",d.tail_ms);
    num("stale",d.stale);
    num("input_gain_db",xmini::input_gain_db());
    num("input_gain_actual_db",xmini::input_gain_actual_db());
    flag("input_gain_ok",xmini::input_gain_ok());
    num("up_peak",d.peak);
    num("drops",d.drops);
    num("dma_discard",d.dma_discard);
    num("full_drop",d.full_drop);
    num("age_drop",d.age_drop);
    num("clear_cold",d.clear_cold);
    num("clear_play",d.clear_play);
    num("clear_cancel",d.clear_cancel);
    num("up_lag_ms",d.lag_ms);
    num("up_lag_max_ms",d.lag_max_ms);
    num("up_lag_avg_ms",d.lag_avg_ms);
    num("full_check_ms",d.full_check_ms);
    num("full_connections",d.full_connections);
    num("ws_wait_ms",d.connection.wait_ms);
    num("ws_upgrade_ms",d.connection.upgrade_ms);
    num("ws_hello_ms",d.connection.hello_ms);
    num("mic_ready_ms",d.connection.ready_ms);
    flag("tls_resume_attempted",d.connection.resume_attempted);
    num("first_audio_ms",a.first_audio_ms);
    num("first_play_ms",a.first_play_ms);
    str("check",check_name(s.result));
    num("http",s.http);
    num("idle_s",s.idle_s);
    flag("mock",s.mock);
    flag("device_ok",s.authenticated);
    flag("nls",s.nls);
    flag("llm",s.llm);
    Settings saved;
    const bool have=load("active",saved);
    flag("service",have && service_ready(saved));
    if (have) {
        str("ssid",saved.ssid);
        str("root",saved.root);
        flag("greeting",saved.expect_greeting);
        flag("allow_http",saved.allow_http);
    }
    ControlStatus cs{};
    if (control_info) control_info(&cs);
    flag("control_ready",cs.ready);
    num("volume",cs.volume_raw);
    num("volume_percent",cs.volume_percent);
    num("resume_percent",cs.resume_percent);
    flag("muted",cs.muted);
    num("brightness",cs.brightness);
    flag("screen_on",!cs.manual_off);
    flag("dimmed",cs.dimmed);
    num("dim_s",cs.dim_s);
    num("off_s",cs.off_s);
    flag("captions",cs.captions);
    str("scene",control_scene_name(cs.scene));
    num("control_revision",cs.revision);
    flag("prefs_dirty",cs.dirty);
    flag("prefs_failed",cs.save_failed);
    str("persistence",cs.save_failed?"failed":cs.dirty?"pending":"saved");
    auto* features=cJSON_AddArrayToObject(root,"features");
    if (features) {
        static const char* const names[]={"audio","display","status","scene_basic"};
        for (const char* feature:names)
            cJSON_AddItemToArray(features,cJSON_CreateString(feature));
    }
    WifiBook book;
    wifi_book_load(book);
    auto* saved_wifi=cJSON_AddArrayToObject(root,"saved_networks");
    if (saved_wifi) {
        for (uint8_t i=0;i<book.count && i<kMaxWifiNetworks;++i)
            cJSON_AddItemToArray(saved_wifi,cJSON_CreateString(book.entries[i].ssid));
    }
    std::unique_ptr<char,decltype(&cJSON_free)> json(cJSON_PrintUnformatted(root),cJSON_free);
    return json?respond(r,"200 OK",json.get()):respond(r,"503 Unavailable","{}");
}
static esp_err_t check(httpd_req_t* r) {
    if (!authorized(r)) return denied(r);
    if (r->content_len) return respond(r,"400 Bad Request","{}");
    if (editable.load() || !begin_check())
        return respond(r,"409 Conflict",R"({"error":"请在设备已联网、对话结束且没有自检任务时再试"})");
    return respond(r,"202 Accepted",R"({"check":"running"})");
}
static esp_err_t networks(httpd_req_t* r) {
    if (!authorized(r) && !first_setup()) return denied(r);
    Maintenance guard;
    if (!guard.active || reboot.load() || (!editable.load() && !online()))
        return respond(r,"409 Conflict",R"({"error":"设备正忙，请稍后扫描"})");
    AccessPoint aps[12]{};
    int count=scan_wifi(aps,12);
    if (count<0) return respond(r,"503 Unavailable",R"({"error":"扫描失败，请输入网络名称"})");
    std::unique_ptr<cJSON,decltype(&cJSON_Delete)> list(cJSON_CreateArray(),cJSON_Delete);
    if (!list) return respond(r,"503 Unavailable","{}");
    for (int i=0;i<count;++i) {
        auto* item=cJSON_CreateObject();
        if (!item) break;
        cJSON_AddItemToArray(list.get(),item);
        cJSON_AddStringToObject(item,"ssid",aps[i].ssid);
        cJSON_AddNumberToObject(item,"rssi",aps[i].rssi);
    }
    std::unique_ptr<char,decltype(&cJSON_free)> json(cJSON_PrintUnformatted(list.get()),cJSON_free);
    return json?respond(r,"200 OK",json.get()):respond(r,"503 Unavailable","{}");
}
static esp_err_t configure(httpd_req_t* r) {
    const bool network=std::strcmp(r->uri,"/api/wifi")==0;
    // The device's own AP allows only the Wi-Fi provisioning action without
    // a login, and only before the first configuration has been saved.
    if (!authorized(r) && !(network && first_setup())) return denied(r);
    if (reboot.load())
        return respond(r,"409 Conflict",R"({"error":"设备正在重启，请稍后刷新"})");
    if (editable.load() && !network)
        return respond(r,"409 Conflict",R"({"error":"请先连接 Wi-Fi"})");
    Maintenance guard;
    if (!guard.active) return respond(r,"409 Conflict",R"({"error":"设备正忙，请在待机时保存"})");
    if (!network && !online())
        return respond(r,"409 Conflict",R"({"error":"请先完成 Wi-Fi 配网"})");
    if (!r->content_len || r->content_len>2048)
        return respond(r,"413 Payload Too Large",R"({"error":"提交内容过长"})");
    std::unique_ptr<char[]> body(new(std::nothrow) char[r->content_len+1]);
    if (!body) return respond(r,"503 Unavailable","{}");
    size_t n=0;
    while (n<r->content_len) {
        int res=httpd_req_recv(r,body.get()+n,r->content_len-n);
        if (res<=0) return ESP_FAIL;
        n+=res;
    }
    body[n]=0;
    Settings s;
    const char* error=nullptr;
    if (network) {
        Settings saved;
        WifiBook book;
        wifi_book_load(book);
        error=parse_network(body.get(),n,load("active",saved)?&saved:nullptr,s,&book);
        if (error) return respond(r,"400 Bad Request",error);
        if (!wifi_find(book,s.ssid) && book.count>=kMaxWifiNetworks)
            return respond(r,"409 Conflict",R"({"error":"最多保存 8 组 Wi-Fi，请先忘记不用的网络"})");
        if (!stage(s))
            return respond(r,"500 Internal Server Error",R"({"error":"NVS 写入失败，旧设置未变"})");
    } else {
        Settings active;
        if (!load("active",active))
            return respond(r,"409 Conflict",R"({"error":"请先完成 Wi-Fi 配网"})");
        error=parse_service(body.get(),n,active,s);
        if (error) return respond(r,"400 Bad Request",error);
        if (!promote(s))
            return respond(r,"500 Internal Server Error",R"({"error":"NVS 写入失败，旧设置未变"})");
    }
    auto err=respond(r,"202 Accepted",network?R"({"pending":true})":R"({"saved":true})");
    reboot=true;
    return err;
}
static esp_err_t forget_wifi(httpd_req_t* r) {
    if (!authorized(r)) return denied(r);
    if (reboot.load())
        return respond(r,"409 Conflict",R"({"error":"设备正在重启，请稍后刷新"})");
    Maintenance guard;
    if (!guard.active)
        return respond(r,"409 Conflict",R"({"error":"设备正忙，请在待机时修改网络"})");
    if (!r->content_len || r->content_len>256)
        return respond(r,"413 Payload Too Large",R"({"error":"提交内容过长"})");
    char body[257]{};
    for (size_t pos=0;pos<r->content_len;) {
        const int n=httpd_req_recv(r,body+pos,r->content_len-pos);
        if (n<=0) return ESP_FAIL;
        pos+=size_t(n);
    }
    body[r->content_len]=0;
    std::unique_ptr<cJSON,decltype(&cJSON_Delete)> obj(
        cJSON_ParseWithOpts(body,nullptr,true),cJSON_Delete);
    const cJSON* ssid=obj?cJSON_GetObjectItemCaseSensitive(obj.get(),"ssid"):nullptr;
    if (!cJSON_IsString(ssid) || !ssid->valuestring[0] ||
        std::strlen(ssid->valuestring)>=33)
        return respond(r,"400 Bad Request",R"({"error":"请选择要忘记的网络"})");
    Settings active;
    if (load("active",active) && !std::strcmp(active.ssid,ssid->valuestring))
        return respond(r,"409 Conflict",R"({"error":"当前正在使用的网络不能移除，请直接配置新网络"})");
    WifiBook book;
    wifi_book_load(book);
    if (!wifi_forget(book,ssid->valuestring))
        return respond(r,"404 Not Found",R"({"error":"没有找到这个已保存网络"})");
    if (!wifi_book_save(book))
        return respond(r,"500 Internal Server Error",R"({"error":"保存网络列表失败"})");
    return respond(r,"200 OK",R"({"forgotten":true})");
}
static esp_err_t control(httpd_req_t* r) {
    if (!authorized(r)) return denied(r);
    if (reboot.load())
        return respond(r,"409 Conflict",R"({"error":"设备正在重启，请稍后刷新"})");
    if (!control_action)
        return respond(r,"503 Service Unavailable",R"({"error":"控制服务尚未就绪"})");
    if (!r->content_len || r->content_len>1024)
        return respond(r,"413 Payload Too Large",R"({"error":"控制内容过长"})");
    char body[1025]{};
    for (size_t pos=0;pos<r->content_len;) {
        const int n=httpd_req_recv(r,body+pos,r->content_len-pos);
        if (n<=0) return ESP_FAIL;
        pos+=size_t(n);
    }
    body[r->content_len]=0;
    char out[1024]{};
    int status=400;
    const bool ok=control_action(body,r->content_len,out,sizeof(out),&status);
    if (!ok && !out[0]) {
        const char* message=status==409?R"({"error":"设备对话中或正忙，请稍后重试"})":
            status==504?R"({"error":"设备没有在预算内确认执行结果"})":
            R"({"error":"控制参数无效"})";
        std::snprintf(out,sizeof(out),"%s",message);
    }
    const char* text=status==200?"200 OK":status==400?"400 Bad Request":
        status==409?"409 Conflict":status==504?"504 Gateway Timeout":"500 Internal Server Error";
    if (!out[0]) std::snprintf(out,sizeof(out),"%s",R"({"error":"控制失败"})");
    return respond(r,text,out);
}
static esp_err_t agent(httpd_req_t* r) {
    if (!authorized(r)) return denied(r);
    if (editable || reboot || !online())
        return respond(r,"409 Conflict",R"({"error":"请先连接 Wi-Fi"})");
    Maintenance guard;
    if (!guard.active) return respond(r,"409 Conflict",R"({"error":"正在对话或检测，请稍后重试"})");
    Settings cfg;
    std::string ws;
    if (!load("active",cfg) || !service_ready(cfg) || !endpoint(cfg.root,cfg.allow_http,ws))
        return respond(r,"409 Conflict",R"({"error":"请先保存服务地址和令牌"})");
    // The scoped endpoint is available only on a registered, heartbeat-capable server.
    if (!read_status().service.heartbeat)
        return respond(r,"409 Conflict",R"({"error":"请检测服务，确认 AgentServer 已升级至 1.7 并使用独立设备令牌"})");
    const bool post=r->method==HTTP_POST;
    const size_t len=r->content_len;
    if ((post && !len) || (!post && len) || len>16384)
        return respond(r,"400 Bad Request",R"({"error":"请检查配置内容，最大 16 KiB"})");
    constexpr size_t capacity=18432;
    const size_t reserve=cfg.allow_http?20480:49152;
    if (esp_get_free_heap_size()<capacity+len+reserve)
        return respond(r,"503 Unavailable",R"({"error":"设备可用内存不足，请稍后重试"})");
    std::unique_ptr<char[]> out(new(std::nothrow) char[capacity]);
    std::unique_ptr<char[]> body(post?new(std::nothrow) char[len+1]:nullptr);
    if (!out || (post && !body)) return respond(r,"503 Unavailable","{}");
    if (post) {
        for (size_t pos=0;pos<len;) {
            int n=httpd_req_recv(r,body.get()+pos,len-pos);
            if (n<=0) return ESP_FAIL;
            pos+=n;
        }
        body[len]=0;
    }
    const int code=agent_settings(ws,cfg.token,body.get(),len,out.get(),capacity);
    if (code==200) return respond(r,"200 OK",out.get());
    if (code==400) return respond(r,"400 Bad Request",R"({"error":"服务端拒绝了配置，请检查提示词、音色、模型和数值范围"})");
    if (code==401 || code==403) return respond(r,"403 Forbidden",R"({"error":"设备令牌无效或设备已停用"})");
    if (code==413) return respond(r,"413 Payload Too Large",R"({"error":"服务返回内容过长"})");
    return respond(r,"502 Bad Gateway",R"({"error":"无法访问 Agent 配置接口，请检查地址与网络"})");
}
bool serve(const AdminHooks& hooks) {
    read_status=hooks.status;
    begin_check=hooks.check;
    maintenance=hooks.maintenance;
    control_action=hooks.control;
    control_info=hooks.control_status;
    httpd_config_t config=HTTPD_DEFAULT_CONFIG();
    config.max_open_sockets=3;
    config.lru_purge_enable=true;
    config.stack_size=12288;
    config.max_uri_handlers=16;
    config.recv_wait_timeout=5;
    httpd_handle_t server=nullptr;
    if (httpd_start(&server,&config)!=ESP_OK) return false;
    auto add=[&](const char* path,httpd_method_t method,esp_err_t (*handler)(httpd_req_t*)) {
        httpd_uri_t route{};
        route.uri=path;
        route.method=method;
        route.handler=handler;
        return httpd_register_uri_handler(server,&route)==ESP_OK;
    };
    return add("/",HTTP_GET,page) && add("/api/login",HTTP_POST,login) &&
           add("/api/portal",HTTP_GET,portal_status) &&
           add("/api/logout",HTTP_POST,logout) && add("/api/status",HTTP_GET,status) &&
           add("/api/wifi",HTTP_POST,configure) && add("/api/wifi/forget",HTTP_POST,forget_wifi) &&
           add("/api/agent",HTTP_GET,agent) &&
           add("/api/agent",HTTP_POST,agent) &&
           add("/api/factory-reset",HTTP_POST,factory) &&
           add("/api/networks",HTTP_GET,networks) && add("/api/check",HTTP_POST,check) &&
           add("/api/config",HTTP_POST,configure) && add("/api/control",HTTP_POST,control);
}
bool restart_requested() { return reboot.load(); }
void enable_config() { editable=true; }
const char* admin_name() { return admin_account; }
}  // namespace yee
