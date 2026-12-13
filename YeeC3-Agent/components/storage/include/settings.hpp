#pragma once
#include <cstdint>
#include <cstddef>
namespace yee {
struct Settings {
    uint32_t version=1;
    char ssid[33]{};
    char pass[64]{};
    char root[193]{};
    char token[257]{};
    int32_t volume=60;
    uint32_t allow_http=0;
    uint32_t expect_greeting=1;
};
bool valid_network(const Settings& s);
bool service_ready(const Settings& s);
bool valid(const Settings& s);
// Input is a null-terminated JSON buffer of n bytes. Null means success.
const char* parse_network(const char* body,size_t n,const Settings* saved,Settings& out);
const char* parse_service(const char* body,size_t n,const Settings& active,Settings& out);
bool load(const char* key, Settings& out);
bool stage(const Settings& candidate);
bool promote(const Settings& tested);
bool discard();
// Erase all locally saved Wi-Fi and AgentServer settings.
bool factory_reset();
}  // namespace yee
