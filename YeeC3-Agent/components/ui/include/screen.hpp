#pragma once
#include <array>
#include <cstdint>
#include <string_view>
#include "diagnostics.hpp"

namespace yee::ui {
using Frame=std::array<uint8_t,128*8>;
enum class View {
    Boot, Join, Trial, Rollback, NoNetwork, StorageError, WebError, Hotspot, Setup, Saved,
    Clock, Device, Weather, Calendar, AgentSetup, Check, Connect, Greeting, Retry, Listen, Think, Answer, Error
};
struct Screen {
    View view=View::Clock;
    uint32_t now=0, elapsed=0, played_ms=0;
    uint16_t year=0;
    uint8_t month=0,day=0,weekday=0,hour=0,minute=0,volume=0,level=0;
    uint8_t brightness=50;
    int rssi=0;
    int16_t temperature=0;
    bool has_temperature=false;
    bool online=false,dim=false,repeat=false,buffering=false;
    bool captions=true;
    bool notice_error=false;
    Failure error=Failure::None;
    Check check=Check::Untested;
    bool configured=false;
    // The board committed the utterance and is waiting for the server text.
    // Kept separate from "thinking" so the screen matches the microphone.
    bool recognizing=false;
    bool mic_ready=true;
    std::string_view primary,secondary,caption,notice;
    std::string_view weather_city,weather_text,weather_updated,lunar;
};
View choose_view(const Diagnostics& d,bool online,bool device);
void render(Frame& out,const Screen& screen);
bool has_font();
// Peak of a signed PCM16 block, reduced to a 0..12 bar scale.
uint8_t input_level(const Pcm& frame);
} // namespace yee::ui
