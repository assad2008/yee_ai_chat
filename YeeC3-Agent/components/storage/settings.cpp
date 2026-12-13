#include "settings.hpp"
#include "endpoint.hpp"
#include "nvs.h"
#include <cstring>

namespace yee {
bool service_ready(const Settings& s) {
    std::string url;
    return s.root[0] && s.token[0] && endpoint(s.root,s.allow_http,url) && valid_token(s.token);
}
bool valid_network(const Settings& s) {
    if (s.version!=1 || !s.ssid[0] || s.ssid[32] || s.pass[63] || s.root[192] || s.token[256])
        return false;
    if (std::strlen(s.pass)<8 || s.volume<0 || s.volume>80 ||
        s.expect_greeting>1 || s.allow_http>1) return false;
    return (!s.root[0] && !s.token[0]) || service_ready(s);
}
bool valid(const Settings& s) { return valid_network(s) && service_ready(s); }

bool load(const char* key, Settings& out) {
    nvs_handle_t n;
    if (nvs_open("yee_voice",NVS_READONLY,&n)!=ESP_OK) return false;
    size_t len=sizeof(out);
    auto status=nvs_get_blob(n,key,&out,&len);
    nvs_close(n);
    return status==ESP_OK && len==sizeof(out) && valid_network(out);
}

static bool write(const char* key, const Settings* s) {
    nvs_handle_t n;
    if (nvs_open("yee_voice",NVS_READWRITE,&n)!=ESP_OK) return false;
    auto result=s ? nvs_set_blob(n,key,s,sizeof(*s)) : nvs_erase_key(n,key);
    bool ok=(result==ESP_OK || (!s && result==ESP_ERR_NVS_NOT_FOUND)) && nvs_commit(n)==ESP_OK;
    nvs_close(n);
    return ok;
}

bool stage(const Settings& candidate) {
    return valid_network(candidate) && write("pending",&candidate);
}
bool discard() { return write("pending",nullptr); }
bool promote(const Settings& s) {
    if (!valid_network(s) || !write("active",&s)) return false;
    Settings check;
    if (!load("active",check) || std::memcmp(&s,&check,sizeof(s))!=0) return false;
    return true;
}
bool factory_reset() {
    nvs_handle_t n;
    if (nvs_open("yee_voice",NVS_READWRITE,&n)!=ESP_OK) return false;
    const bool ok=nvs_erase_all(n)==ESP_OK && nvs_commit(n)==ESP_OK;
    nvs_close(n);
    return ok;
}
}  // namespace yee
