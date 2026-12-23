#include "agent_tls.hpp"
#include "esp_http_client.h"
#include "probe.hpp"
#include <cstdio>
#include <cstdlib>
#include <cstring>
using namespace yee;
#define CHECK(x) do { if (!(x)) { std::fprintf(stderr,"line %d: %s\n",__LINE__,#x); std::exit(1); } } while(0)
static int64_t clock_us=0;
static int clients=0,requests=0;
static bool tickets=true,close_after_health=false,press=false,denied=false;
int64_t esp_timer_get_time() { return clock_us; }
int esp_transport_ssl_session_ticket_operation(FakeTls* t,TicketOp op) {
    CHECK(t->verified);
    if (op==ESP_TRANSPORT_SESSION_TICKET_SAVE) {
        CHECK(!t->offered);
        t->saved=tickets;
    } else {
        if (!t->saved) return ESP_FAIL;
        t->offered=true;
    }
    return ESP_OK;
}
FakeClient* esp_http_client_init(const esp_http_client_config_t* config) {
    ++clients;
    CHECK(config->disable_auto_redirect && config->timeout_ms==1500);
    if (std::string(config->url).find("https://")==0)
        CHECK(config->transport && config->transport->verified && config->crt_bundle_attach);
    else CHECK(!config->transport);
    return new FakeClient{*config,config->url};
}
int esp_http_client_perform(FakeClient* c) {
    ++requests;
    CHECK(c->authorized);
    auto& cfg=c->config;
    if (!c->connected) {
        esp_http_client_event_t event{cfg.user_data,HTTP_EVENT_ON_CONNECTED};
        cfg.event_handler(&event);
        c->connected=true;
    }
    const bool health=cfg.method==HTTP_METHOD_GET;
    CHECK(c->url.find(health?":808/a/healthz":":808/a/device")!=std::string::npos);
    const char* body=health?R"({"ok":true,"mock_pipeline":false,"idle_timeout_s":30})":
        R"({"configured":true,"nls_configured":true,"llm_configured":true,"heartbeat":true})";
    esp_http_client_event_t data{cfg.user_data,HTTP_EVENT_ON_DATA,body,int(std::strlen(body))};
    CHECK(cfg.event_handler(&data)==ESP_OK);
    c->status=denied?401:200;
    if (health && close_after_health) c->connected=false;
    if (health && press) set_voice_priority(true);
    clock_us+=25000;
    return ESP_OK;
}
int main() {
    const std::string ws="wss://host:808/a/ws";
    const auto full=check_service(ws,"test");
    CHECK(full.usable() && full.idle_s==30 && full.heartbeat);
    CHECK(clients==1 && requests==2 && full.connections==1 && full.elapsed_ms==50);
    auto& tls=agent_tls();
    CHECK(tls.has_session() && tls.prepare(ws)->offered);
    tls.connected();
    tls.finish(true);
    CHECK(check_service(ws,"test",true).usable() && requests==3 && clients==2);
    CHECK(!tls.prepare("wss://host:809/a/ws")->offered);
    tls.connected();
    tls.finish(true);
    CHECK(!tls.prepare("wss://other:809/a/ws")->offered);
    tls.connected();
    tls.finish(true);
    clock_us+=600000000;
    CHECK(!tls.prepare("wss://other:809/a/ws")->offered);
    tls.finish(false);
    tickets=false;
    close_after_health=true;
    auto closed=check_service(ws,"test");
    CHECK(closed.usable() && closed.connections==2 && !tls.has_session());
    tickets=true;
    denied=true;
    CHECK(check_service(ws,"test").result==Check::Auth && !tls.has_session());
    denied=false;
    press=true;
    const int before=requests;
    CHECK(check_service(ws,"test").result==Check::Running && requests==before+1);
    CHECK(check_service(ws,"test",true).result==Check::Running && requests==before+1);
    set_voice_priority(false);
    press=false;
    CHECK(check_service("ws://host:808/a/ws","test").usable());
    std::puts("PASS probe reuse, fallback, preemption and endpoint-bound TLS cache");
}
