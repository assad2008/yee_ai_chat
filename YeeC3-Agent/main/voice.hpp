#pragma once
#include "settings.hpp"
#include "diagnostics.hpp"
namespace yee {
bool start_audio_workers(const Settings& settings,bool sound);
void toggle_voice();
void stop_voice();
Diagnostics diagnostics();
bool request_check();
bool set_maintenance(bool enter);
struct VoiceDisplay {
    Diagnostics state;
    std::string caption, notice;
    uint32_t played_ms=0;
    uint8_t level=0;
    bool recognizing=false;
};
void snapshot(VoiceDisplay& view);
// Wake the UI task for a state boundary (listening/recognizing/play/cancel).
void notify_screen();
}
