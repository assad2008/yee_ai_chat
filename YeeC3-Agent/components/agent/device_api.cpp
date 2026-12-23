#include "probe.hpp"
#include "agent_tls.hpp"
#include "esp_timer.h"
#include "esp_app_desc.h"
#include "esp_http_client.h"
#include "esp_crt_bundle.h"
#include <cstring>
#include <memory>
#include <new>

namespace yee {
namespace {
struct Response {
    char* body;
    size_t capacity;
    size_t length=0;
    bool overflow=false;
    AgentTls* tls=nullptr;
    unsigned connections=0;
};
esp_err_t collect(esp_http_client_event_t* event) {
    auto& res=*static_cast<Response*>(event->user_data);
    if (event->event_id==HTTP_EVENT_ON_CONNECTED) {
        ++res.connections;
        if (res.tls) res.tls->connected();
    }
    if (voice_priority()) return ESP_FAIL;
    if (event->event_id!=HTTP_EVENT_ON_DATA || event->data_len<=0) return ESP_OK;
    const size_t n=size_t(event->data_len);
    if (n>res.capacity-res.length) { res.overflow=true; return ESP_FAIL; }
    std::memcpy(res.body+res.length,event->data,n);
    res.length+=n;
    return ESP_OK;
}
bool request(esp_http_client_handle_t client,Response& data,bool device,Probe& out) {
    out.result=Check::Network;
    out.http=0;
    data.length=0;
    data.overflow=false;
    if (voice_priority()) { out.result=Check::Running; return false; }
    const bool ok=esp_http_client_perform(client)==ESP_OK;
    const int status=esp_http_client_get_status_code(client);
    if (data.overflow) { out.result=Check::TooLarge; return false; }
    return ok && parse_check(out,device,status,data.body,data.length);
}
} // namespace
int agent_settings(const std::string& ws,const std::string& token,const char* json,
                   size_t length,char* response,size_t capacity) {
    // Always use the verified board configuration, never a browser-provided URL.
    const auto url=service_root(ws)+"/device/agent-config?scope=device";
    Response res{response,capacity-1};
    esp_http_client_config_t cfg{};
    cfg.url=url.c_str();
    cfg.method=json?HTTP_METHOD_POST:HTTP_METHOD_GET;
    cfg.timeout_ms=2500;
    cfg.disable_auto_redirect=true;
    cfg.event_handler=collect;
    cfg.user_data=&res;
    if (url.rfind("https://",0)==0) cfg.crt_bundle_attach=esp_crt_bundle_attach;
    auto client=esp_http_client_init(&cfg);
    if (!client) return 503;
    const auto auth="Bearer "+token;
    bool ok=esp_http_client_set_header(client,"Authorization",auth.c_str())==ESP_OK;
    if (json) ok=ok && esp_http_client_set_header(client,"Content-Type","application/json")==ESP_OK &&
                    esp_http_client_set_post_field(client,json,int(length))==ESP_OK;
    ok=ok && esp_http_client_perform(client)==ESP_OK;
    const int status=esp_http_client_get_status_code(client);
    esp_http_client_cleanup(client);
    response[res.length]=0;
    if (res.overflow) return 413;
    return ok && res.length?status:502;
}
Probe check_service(const std::string& ws,const std::string& token,bool heartbeat) {
    // Only called with the normalized /ws URI. Preserve any reverse proxy prefix.
    Probe result;
    if (voice_priority()) { result.result=Check::Running; return result; }
    const auto base=service_root(ws);
    if (base.empty()) { result.result=Check::Format; return result; }
    result.result=Check::Network;
    const auto started=esp_timer_get_time();
    std::unique_ptr<char[]> buf(new(std::nothrow) char[2048]);
    if (!buf) return result;
    Response data{buf.get(),2048};
    const auto url=base+(heartbeat?"/device":"/healthz");
    esp_http_client_config_t config{};
    config.url=url.c_str();
    config.method=heartbeat?HTTP_METHOD_POST:HTTP_METHOD_GET;
    config.timeout_ms=1500;
    config.disable_auto_redirect=true;
    config.event_handler=collect;
    config.user_data=&data;
    if (base.rfind("https://",0)==0) {
        config.crt_bundle_attach=esp_crt_bundle_attach;
#if CONFIG_ESP_HTTP_CLIENT_ENABLE_CUSTOM_TRANSPORT && CONFIG_ESP_TLS_CLIENT_SESSION_TICKETS
        config.transport=agent_tls().prepare(ws);
        if (config.transport) data.tls=&agent_tls();
#endif
    }
    auto client=esp_http_client_init(&config);
    if (!client) {
        if (data.tls) data.tls->finish(false);
        return result;
    }
    const auto auth="Bearer "+token;
    const auto* app=esp_app_get_description();
    if (esp_http_client_set_header(client,"Authorization",auth.c_str())==ESP_OK &&
        (!app || !app->version[0] ||
         esp_http_client_set_header(client,"X-Yee-Firmware-Version",app->version)==ESP_OK)) {
        // Same origin and headers. Let IDF reuse the connection or reconnect
        // if the reverse proxy explicitly closed it after /healthz.
        if (request(client,data,heartbeat,result) && !heartbeat) {
            if (esp_http_client_set_url(client,(base+"/device").c_str())==ESP_OK &&
                esp_http_client_set_method(client,HTTP_METHOD_POST)==ESP_OK)
                request(client,data,true,result);
            else result.result=Check::Network;
        }
    }
    esp_http_client_cleanup(client);
    if (data.tls) data.tls->finish(result.usable() || voice_priority());
    result.elapsed_ms=uint32_t((esp_timer_get_time()-started)/1000);
    result.connections=data.connections;
    return result;
}
} // namespace yee
