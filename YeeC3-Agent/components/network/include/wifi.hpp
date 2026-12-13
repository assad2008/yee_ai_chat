#pragma once
#include "settings.hpp"
#include <cstddef>

namespace yee {
struct AccessPoint { char ssid[33]; int rssi; };
// NONE keeps the radio awake for low-latency audio. MIN_MODEM is only safe
// while no conversation is active; the playback FIFO cannot absorb DTIM bursts.
enum class WifiPs { None, MinModem };
bool apply_wifi_ps(WifiPs mode);
WifiPs wifi_ps();
int scan_wifi(AccessPoint* output, size_t limit);
unsigned wifi_reason();
int wifi_signal();
void network_init();
bool connect(const Settings& cfg);
bool online();
bool retry_exhausted();
unsigned wifi_failures();
bool portal_connected();
void ip_address(char* buf, size_t n);
void start_ap(const char* ssid,const char* pass);
}  // namespace yee
