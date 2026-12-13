#include "oled.hpp"
#include "screen.hpp"
#include <array>
#include <cstring>
#include <algorithm>

namespace yee {
static i2c_master_dev_handle_t panel;
static std::array<uint8_t,1024> image{};
static std::array<uint8_t,1024> previous{};
static bool force=true,dimmed=false;
static bool transmit(const uint8_t* bytes,size_t length) {
    return i2c_master_transmit(panel,bytes,length,50)==ESP_OK;
}
bool open_screen(i2c_master_dev_handle_t dev) {
    if (!dev) return false;
    panel=dev;
    force=true;
    // Page addressing, horizontal and vertical remap.
    constexpr uint8_t init[]={0,0xae,0xd5,0x80,0xa8,63,0xd3,0,0x40,0x8d,0x14,0x20,2,
                              0xa1,0xc8,0xda,0x12,0x81,0x80,0xd9,0xf1,0xdb,0x40,0xa4,0xa6,0xaf};
    dimmed=false;
    if (!transmit(init,sizeof(init))) panel=nullptr;
    return panel!=nullptr;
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
    if (!panel) return;
    if (dimmed!=screen.dim) {
        const uint8_t cmd[]={0,0x81,uint8_t(screen.dim?0x20:0x80)};
        if (transmit(cmd,sizeof(cmd))) dimmed=screen.dim;
    }
    ui::render(image,screen);
    flush();
}
} // namespace yee
