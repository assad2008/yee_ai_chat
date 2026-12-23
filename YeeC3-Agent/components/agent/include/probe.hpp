#pragma once
#include <cstddef>
#include <cstdint>
#include <string>
namespace yee {
enum class Check { Untested, Running, Ready, Mock, Offline, Clock, Network, Auth, Http,
                   Format, Storage, Unconfigured, TooLarge };
const char* check_name(Check result);
struct Probe {
    Check result=Check::Untested;
    int http=0;
    bool mock=false, nls=false, llm=false, authenticated=false;
    uint32_t idle_s=0;
    bool heartbeat=false;
    uint32_t elapsed_ms=0,connections=0;
    // Last valid AgentServer version reported by /healthz or /device.
    char version[32]{};
    bool usable() const { return result==Check::Ready || result==Check::Mock; }
};
// 'device' selects POST /device after a successful GET /healthz.
bool parse_check(Probe& out,bool device,int status,const char* body,size_t length);
std::string service_root(const std::string& ws);
// Voice button requests have priority over background health checks.
void set_voice_priority(bool active);
bool voice_priority();
Probe check_service(const std::string& ws,const std::string& token,bool heartbeat=false);
int agent_settings(const std::string& ws,const std::string& token,const char* json,
                   size_t length,char* response,size_t capacity);
} // namespace yee
