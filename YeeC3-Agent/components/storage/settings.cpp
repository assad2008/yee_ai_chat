#include "settings.hpp"
#include "endpoint.hpp"
#include "nvs.h"
#include <cstring>

namespace yee {
namespace {
constexpr const char* kNamespace="yee_voice";
constexpr const char* kWifiBookKey="wifi_book";
constexpr uint32_t kWifiBookVersion=1;

bool valid_wifi_entry(const WifiEntry& e) {
    if (!e.ssid[0] || e.ssid[32] || e.pass[63]) return false;
    const size_t sl=std::strlen(e.ssid);
    const size_t pl=std::strlen(e.pass);
    return sl>0 && sl<sizeof(e.ssid) && pl>=8 && pl<sizeof(e.pass);
}

bool valid_wifi_book(const WifiBook& b) {
    if (b.version!=kWifiBookVersion || b.count>kMaxWifiNetworks) return false;
    for (uint8_t i=0;i<b.count;++i)
        if (!valid_wifi_entry(b.entries[i])) return false;
    return true;
}

bool read_wifi_book_blob(WifiBook& out) {
    nvs_handle_t n;
    if (nvs_open(kNamespace,NVS_READONLY,&n)!=ESP_OK) return false;
    size_t len=sizeof(out);
    const auto status=nvs_get_blob(n,kWifiBookKey,&out,&len);
    nvs_close(n);
    return status==ESP_OK && len==sizeof(out) && valid_wifi_book(out);
}
}  // namespace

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

bool wifi_book_load(WifiBook& out) {
    out=WifiBook{};
    if (read_wifi_book_blob(out) && out.count>0) return true;
    out=WifiBook{};
    Settings active;
    if (!load("active",active)) return false;
    out.version=kWifiBookVersion;
    if (!wifi_remember(out,active.ssid,active.pass)) return false;
    return out.count>0;
}

bool wifi_book_save(const WifiBook& book) {
    if (!valid_wifi_book(book)) return false;
    nvs_handle_t n;
    if (nvs_open(kNamespace,NVS_READWRITE,&n)!=ESP_OK) return false;
    const auto result=book.count
        ? nvs_set_blob(n,kWifiBookKey,&book,sizeof(book))
        : nvs_erase_key(n,kWifiBookKey);
    const bool written=(result==ESP_OK || (!book.count && result==ESP_ERR_NVS_NOT_FOUND));
    const bool committed=written && nvs_commit(n)==ESP_OK;
    nvs_close(n);
    if (!committed) return false;
    if (!book.count) return true;
    WifiBook check{};
    return read_wifi_book_blob(check) && std::memcmp(&check,&book,sizeof(book))==0;
}

const WifiEntry* wifi_find(const WifiBook& book, const char* ssid) {
    if (!ssid) return nullptr;
    const uint8_t limit=book.count<=kMaxWifiNetworks?book.count:uint8_t(kMaxWifiNetworks);
    for (uint8_t i=0;i<limit;++i)
        if (!std::strcmp(book.entries[i].ssid,ssid)) return &book.entries[i];
    return nullptr;
}

bool wifi_remember(WifiBook& book, const char* ssid, const char* pass) {
    if (!ssid || !pass) return false;
    WifiEntry entry{};
    if (std::strlen(ssid)>=sizeof(entry.ssid) || std::strlen(pass)>=sizeof(entry.pass))
        return false;
    std::strcpy(entry.ssid,ssid);
    std::strcpy(entry.pass,pass);
    if (!valid_wifi_entry(entry)) return false;
    WifiBook next{};
    next.version=kWifiBookVersion;
    next.count=1;
    next.entries[0]=entry;
    const uint8_t limit=book.count<=kMaxWifiNetworks?book.count:uint8_t(kMaxWifiNetworks);
    for (uint8_t i=0;i<limit && next.count<kMaxWifiNetworks;++i) {
        const auto& old=book.entries[i];
        if (!std::strcmp(old.ssid,entry.ssid)) continue;
        next.entries[next.count++]=old;
    }
    book=next;
    return true;
}

bool wifi_forget(WifiBook& book, const char* ssid) {
    if (!ssid) return false;
    const uint8_t limit=book.count<=kMaxWifiNetworks?book.count:uint8_t(kMaxWifiNetworks);
    uint8_t index=limit;
    for (uint8_t i=0;i<limit;++i)
        if (!std::strcmp(book.entries[i].ssid,ssid)) { index=i; break; }
    if (index==limit) return false;
    for (uint8_t i=index;i+1<limit;++i) book.entries[i]=book.entries[i+1];
    if (limit) book.entries[limit-1]=WifiEntry{};
    book.count=uint8_t(limit-1);
    return true;
}

bool stage(const Settings& candidate) {
    return valid_network(candidate) && write("pending",&candidate);
}
bool discard() { return write("pending",nullptr); }
bool promote(const Settings& s) {
    if (!valid_network(s)) return false;
    WifiBook book;
    wifi_book_load(book);
    WifiBook next=book;
    if (wifi_remember(next,s.ssid,s.pass) &&
        std::memcmp(&next,&book,sizeof(next))!=0) {
        if (!wifi_book_save(next)) return false;
    }
    if (!write("active",&s)) return false;
    Settings check;
    if (!load("active",check) || std::memcmp(&s,&check,sizeof(s))!=0) return false;
    return true;
}
bool factory_reset() {
    nvs_handle_t n;
    if (nvs_open(kNamespace,NVS_READWRITE,&n)!=ESP_OK) return false;
    const bool ok=nvs_erase_all(n)==ESP_OK && nvs_commit(n)==ESP_OK;
    nvs_close(n);
    return ok;
}
}  // namespace yee
