#include "probe.hpp"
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
};
esp_err_t collect(esp_http_client_event_t* event) {
    if (voice_priority()) return ESP_FAIL;
    if (event->event_id!=HTTP_EVENT_ON_DATA || event->data_len<=0) return ESP_OK;
    auto& res=*static_cast<Response*>(event->user_data);
    const size_t n=size_t(event->data_len);
    if (n>res.capacity-res.length) { res.overflow=true; return ESP_FAIL; }
    std::memcpy(res.body+res.length,event->data,n);
    res.length+=n;
    return ESP_OK;
}
bool request(const std::string& url,const std::string& token,bool device,Probe& out) {
    out.result=Check::Network;
    out.http=0;
    std::unique_ptr<char[]> buf(new(std::nothrow) char[2048]);
    if (!buf) return false;
    Response data{buf.get(),2048};
    Response* res=&data;
    esp_http_client_config_t config{};
    config.url=url.c_str();
    config.method=device?HTTP_METHOD_POST:HTTP_METHOD_GET;
    config.timeout_ms=1500;
    config.disable_auto_redirect=true;
    config.event_handler=collect;
    config.user_data=res;
    if (url.rfind("https://",0)==0) config.crt_bundle_attach=esp_crt_bundle_attach;
    auto client=esp_http_client_init(&config);
    if (!client) return false;
    const auto auth="Bearer "+token;
    const auto err=esp_http_client_set_header(client,"Authorization",auth.c_str());
    const auto* app=esp_app_get_description();
    const bool version_ok=!app || !app->version[0] ||
        esp_http_client_set_header(client,"X-Yee-Firmware-Version",app->version)==ESP_OK;
    const bool ok=err==ESP_OK && version_ok && esp_http_client_perform(client)==ESP_OK;
    const int status=esp_http_client_get_status_code(client);
    esp_http_client_cleanup(client);
    if (res->overflow) { out.result=Check::TooLarge; return false; }
    return ok && parse_check(out,device,status,res->body,res->length);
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
    if (heartbeat || request(base+"/healthz",token,false,result)) {
        if (voice_priority()) { result.result=Check::Running; return result; }
        request(base+"/device",token,true,result);
    }
    return result;
}
} // namespace yee
