#pragma once
#include "esp_transport_ssl.h"
#include <string>
enum Method { HTTP_METHOD_GET,HTTP_METHOD_POST };
enum Event { HTTP_EVENT_ON_CONNECTED,HTTP_EVENT_ON_DATA };
struct esp_http_client_event_t {
    void* user_data;
    Event event_id;
    const char* data=nullptr;
    int data_len=0;
};
struct esp_http_client_config_t {
    const char* url;
    Method method;
    int timeout_ms;
    bool disable_auto_redirect;
    int (*event_handler)(esp_http_client_event_t*);
    void* user_data;
    int (*crt_bundle_attach)(void*);
    FakeTls* transport;
};
struct FakeClient {
    esp_http_client_config_t config;
    std::string url;
    bool connected=false,authorized=false;
    int status=0;
};
using esp_http_client_handle_t=FakeClient*;
FakeClient* esp_http_client_init(const esp_http_client_config_t*);
int esp_http_client_perform(FakeClient*);
inline int esp_http_client_set_url(FakeClient* c,const char* url) { c->url=url; return ESP_OK; }
inline int esp_http_client_set_method(FakeClient* c,Method m) { c->config.method=m; return ESP_OK; }
inline int esp_http_client_set_header(FakeClient* c,const char* key,const char* value) {
    if (std::string(key)=="Authorization") c->authorized=std::string(value)=="Bearer test";
    return ESP_OK;
}
inline int esp_http_client_set_post_field(FakeClient*,const char*,int) { return ESP_OK; }
inline int esp_http_client_get_status_code(FakeClient* c) { return c->status; }
inline void esp_http_client_cleanup(FakeClient* c) { delete c; }
