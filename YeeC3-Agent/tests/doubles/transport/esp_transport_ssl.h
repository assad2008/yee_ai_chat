#pragma once
#include <cstdint>
using esp_err_t=int;
constexpr int ESP_OK=0,ESP_FAIL=-1;
struct FakeTls {
    bool verified=false,saved=false,offered=false;
};
using esp_transport_handle_t=FakeTls*;
enum TicketOp { ESP_TRANSPORT_SESSION_TICKET_SAVE, ESP_TRANSPORT_SESSION_TICKET_USE };
inline esp_transport_handle_t esp_transport_ssl_init() { return new FakeTls; }
inline void esp_transport_set_default_port(FakeTls*,int) {}
inline void esp_transport_ssl_crt_bundle_attach(FakeTls* t,int (*attach)(void*)) { t->verified=attach; }
inline void esp_transport_destroy(FakeTls* t) { delete t; }
inline void esp_transport_close(FakeTls*) {}
int esp_transport_ssl_session_ticket_operation(FakeTls*,TicketOp);
