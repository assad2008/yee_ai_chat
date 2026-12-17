#pragma once
#include <cstdint>
#include <cstddef>
namespace yee {
constexpr size_t kMaxWifiNetworks = 8;

struct WifiEntry {
    char ssid[33]{};
    char pass[64]{};
};

// Saved Wi-Fi credentials, most recently used first.  Kept separate from the
// Settings blob so existing active/pending records and service settings stay
// compatible across upgrades.
struct WifiBook {
    uint32_t version = 1;
    uint8_t count = 0;
    uint8_t reserved[3]{};
    WifiEntry entries[kMaxWifiNetworks]{};
};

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
const char* parse_network(const char* body,size_t n,const Settings* saved,Settings& out,
                          const WifiBook* book=nullptr);
const char* parse_service(const char* body,size_t n,const Settings& active,Settings& out);
bool load(const char* key, Settings& out);
bool stage(const Settings& candidate);
bool promote(const Settings& tested);
bool discard();
// Multi-network credentials.  load() also migrates the legacy single active
// network into the book when no book blob exists yet.
bool wifi_book_load(WifiBook& out);
bool wifi_book_save(const WifiBook& book);
const WifiEntry* wifi_find(const WifiBook& book, const char* ssid);
bool wifi_remember(WifiBook& book, const char* ssid, const char* pass);
bool wifi_forget(WifiBook& book, const char* ssid);
// Erase all locally saved Wi-Fi and AgentServer settings.
bool factory_reset();
}  // namespace yee
