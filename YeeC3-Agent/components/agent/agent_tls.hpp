#pragma once
#include "esp_transport_ssl.h"
#include <string>

namespace yee {
// One owner: network_worker serializes probes and conversations. The admin
// settings proxy runs on another task and must use its own HTTP client.
class AgentTls {
public:
    AgentTls()=default;
    AgentTls(const AgentTls&)=delete;
    AgentTls& operator=(const AgentTls&)=delete;
    ~AgentTls() { reset(); }
    esp_transport_handle_t prepare(const std::string& ws);
    void connected();
    bool has_session() const { return saved_; }
    void finish(bool success);
private:
    void reset();
    esp_transport_handle_t base_=nullptr;
    std::string endpoint_;
    int64_t saved_at_=0;
    bool saved_=false;
};
AgentTls& agent_tls();
} // namespace yee
