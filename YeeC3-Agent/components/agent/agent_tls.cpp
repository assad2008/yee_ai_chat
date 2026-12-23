#include "agent_tls.hpp"
#include "esp_crt_bundle.h"
#include "esp_timer.h"

namespace yee {
AgentTls& agent_tls() {
    static AgentTls transport;
    return transport;
}

void AgentTls::reset() {
    if (base_) esp_transport_destroy(base_);
    base_=nullptr;
    saved_=false;
    endpoint_.clear();
}

esp_transport_handle_t AgentTls::prepare(const std::string& ws) {
    // Restrict reuse to the exact configured endpoint, including port and
    // proxy prefix. Keep only a short-lived session in RAM, no idle socket.
    constexpr int64_t lifetime_us=10LL*60*1000000;
    if (endpoint_!=ws || (saved_ && esp_timer_get_time()-saved_at_>=lifetime_us))
        reset();
    if (ws.rfind("wss://",0)!=0) return nullptr;
    if (!base_) {
        base_=esp_transport_ssl_init();
        if (!base_) return nullptr;
        esp_transport_set_default_port(base_,443);
        esp_transport_ssl_crt_bundle_attach(base_,esp_crt_bundle_attach);
        endpoint_=ws;
    }
    return base_;
}

void AgentTls::connected() {
#if CONFIG_ESP_TLS_CLIENT_SESSION_TICKETS
    // SAVE replaces IDF's owned ticket. Do it only on a fresh transport,
    // then USE binds that same ticket for subsequent TLS connections.
    if (!base_ || saved_) return;
    if (esp_transport_ssl_session_ticket_operation(base_,ESP_TRANSPORT_SESSION_TICKET_SAVE)==ESP_OK &&
        esp_transport_ssl_session_ticket_operation(base_,ESP_TRANSPORT_SESSION_TICKET_USE)==ESP_OK) {
        saved_=true;
        saved_at_=esp_timer_get_time();
    }
#endif
}

void AgentTls::finish(bool success) {
    // The HTTP / WebSocket client has been destroyed and callbacks stopped.
    // Evict on failure. Never replay a failed request or automatically open
    // the microphone to retry a rejected WebSocket upgrade.
    if (!success || !saved_) reset();
    else esp_transport_close(base_);
}
} // namespace yee
