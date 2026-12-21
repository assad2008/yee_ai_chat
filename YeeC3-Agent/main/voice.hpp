#pragma once
#include "settings.hpp"
#include "diagnostics.hpp"
#include "control.hpp"
namespace yee {
// Loads the independent preference record, migrates legacy Settings.volume on
// first boot and starts the control worker. Returns the effective raw volume.
struct PageInfo {
    ControlPage page=ControlPage::None;
    char city[24]{};
    char text[40]{};
    char updated[12]{};
    char lunar[48]{};
    int32_t temperature=0;
    bool has_temperature=false;
};
int control_initialize(int legacy_volume_raw);
void control_snapshot(ControlStatus& out);
bool control_http(const char* body,size_t length,char* out,size_t capacity,int* http_status);
void control_user_wake();
bool control_take_page_request(PageInfo& out);
void control_note_dimmed(bool dimmed);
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
    bool recognizing=false, mic_ready=false;
    bool notice_error=false;
};
void snapshot(VoiceDisplay& view);
// Wake the UI task for a state boundary (listening/recognizing/play/cancel).
void notify_screen();
}
