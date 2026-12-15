#include "oled.hpp"
#include "screen.hpp"
#include <array>
#include <cstring>
#include <algorithm>
#include <mutex>

namespace yee {
static i2c_master_dev_handle_t panel;
static std::array<uint8_t,1024> image{};
static std::array<uint8_t,1024> previous{};
static bool force=true,powered=true;
static uint8_t contrast=0x80;
static std::mutex panel_mutex;

static uint8_t contrast_for(int percent,bool dim) {
    const int p=std::max(1,std::min(100,percent));
    int normal=(p*255+50)/100;
    if (normal<1) normal=1;
    if (normal>255) normal=255;
    // Keep 50% exactly at the historical 0x80 level.
    if (p==50) normal=0x80;
    if (!dim) return uint8_t(normal);
    int low=normal/4;
    if (low<2) low=2;
    return uint8_t(low);
}
static bool transmit(const uint8_t* bytes,size_t length) {
    if (!panel) return false;
    return i2c_master_transmit(panel,bytes,length,50)==ESP_OK;
}
bool open_screen(i2c_master_dev_handle_t dev) {
    if (!dev) return false;
    std::lock_guard<std::mutex> lock(panel_mutex);
    panel=dev;
    force=true;
    // Page addressing, horizontal and vertical remap.
    constexpr uint8_t init[]={0,0xae,0xd5,0x80,0xa8,63,0xd3,0,0x40,0x8d,0x14,0x20,2,
                              0xa1,0xc8,0xda,0x12,0x81,0x80,0xd9,0xf1,0xdb,0x40,0xa4,0xa6,0xaf};
    contrast=0x80;
    powered=true;
    if (!transmit(init,sizeof(init))) panel=nullptr;
    return panel!=nullptr;
}
bool display_power(bool on) {
    std::lock_guard<std::mutex> lock(panel_mutex);
    if (!panel) return false;
    if (on==powered) return true;
    if (on) {
        // Restore the cached brightness before enabling the panel; the next
        // present() updates it again if the idle dim state changed.
        const uint8_t levels[]={0,0x81,contrast};
        const uint8_t enable[]={0,0xaf};
        if (!transmit(levels,sizeof(levels)) || !transmit(enable,sizeof(enable))) return false;
        force=true;  // The panel missed every frame while it was off.
        powered=true;
        return true;
    }
    const uint8_t disable[]={0,0xae};
    if (!transmit(disable,sizeof(disable))) return false;
    powered=false;
    return true;
}
bool display_set_contrast(int percent,bool dim) {
    std::lock_guard<std::mutex> lock(panel_mutex);
    if (!panel) return false;
    const uint8_t target=contrast_for(percent,dim);
    if (!powered) {
        contrast=target; // applied when the panel is turned back on
        return true;
    }
    if (target==contrast) return true;
    const uint8_t cmd[]={0,0x81,target};
    if (!transmit(cmd,sizeof(cmd))) return false;
    contrast=target;
    return true;
}
bool display_on() {
    std::lock_guard<std::mutex> lock(panel_mutex);
    return powered;
}
static void flush() {
    for (unsigned page=0;page<8;++page) {
        auto* src=image.data()+128*page;
        auto* old=previous.data()+128*page;
        if (!force && !std::memcmp(old,src,128)) continue;
        const uint8_t cmd[]={0,uint8_t(0xb0|page),0,0x10};
        uint8_t data[129]={0x40};
        std::memcpy(data+1,src,128);
        if (transmit(cmd,sizeof(cmd)) && transmit(data,sizeof(data)))
            std::memcpy(old,src,128);
        else { force=true; return; }
    }
    force=false;
}
void present(const ui::Screen& screen) {
    std::lock_guard<std::mutex> lock(panel_mutex);
    if (!panel || !powered) return;
    const uint8_t target=contrast_for(screen.brightness,screen.dim);
    if (target!=contrast) {
        const uint8_t cmd[]={0,0x81,target};
        if (transmit(cmd,sizeof(cmd))) contrast=target;
    }
    ui::render(image,screen);
    flush();
}
} // namespace yee
