#include "oled.hpp"
#include <cstdlib>
#include <cstdio>
#include <cstring>
using namespace yee;
#define CHECK(x) do { if (!(x)) { std::fprintf(stderr,"line %d: %s\n",__LINE__,#x); std::exit(1); } } while(0)

struct SimulatedPanel {
    ui::Frame ram{};
    unsigned page=0, writes=0, commands=0, contrast=0;
    bool on=true;
    bool fail_next=false;
};
int i2c_master_transmit(SimulatedPanel* p,const uint8_t* data,size_t size,int) {
    if (p->fail_next) { p->fail_next=false;return -1; }
    if (data[0]==0) {
        ++p->commands;
        if (size==4) {
            CHECK(data[1]>=0xb0 && data[1]<=0xb7);
            p->page=data[1]-0xb0;
        } else if (size==3 && data[1]==0x81) p->contrast=data[2];
        else if (size==2) {
            if (data[1]==0xae) p->on=false;
            else if (data[1]==0xaf) p->on=true;
        }
    } else {
        CHECK(data[0]==0x40 && size==129);
        std::memcpy(p->ram.data()+128*p->page,data+1,128);
        ++p->writes;
    }
    return ESP_OK;
}
int main() {
    SimulatedPanel panel;
    CHECK(!open_screen(nullptr) && open_screen(&panel));
    ui::Screen s;
    ui::Frame expected{};
    s.month=12;s.day=31;s.hour=23;s.minute=59;
    present(s);
    ui::render(expected,s);
    CHECK(panel.ram==expected && panel.writes==8);
    const auto commands=panel.commands;
    present(s);
    CHECK(panel.writes==8 && panel.commands==commands);
    s.now=1000;
    present(s);
    CHECK(panel.writes>8 && panel.writes<=10);
    s.dim=true;
    present(s);
    CHECK(panel.contrast==0x20);
    s.view=ui::View::Listen;s.dim=false;
    present(s);
    CHECK(panel.contrast==0x80);
    panel.fail_next=true;
    s.view=ui::View::Device;
    s.primary="192.168.100.200";s.secondary="admin";
    present(s);
    const auto before=panel.writes;
    present(s);
    ui::render(expected,s);
    CHECK(panel.writes==before+8 && panel.ram==expected);
    CHECK(display_on());
    CHECK(display_power(false));
    CHECK(!panel.on);
    const auto off_writes=panel.writes,off_commands=panel.commands;
    present(s);
    CHECK(panel.writes==off_writes && panel.commands==off_commands && !panel.on);
    CHECK(display_power(true));
    CHECK(panel.on && display_on() && panel.contrast==0x80);
    const auto on_writes=panel.writes;
    present(s);
    CHECK(panel.writes==on_writes+8);
    panel.fail_next=true;
    CHECK(!display_power(false) && panel.on && display_on());
    // Runtime brightness: 50% keeps 0x80/0x20 compatibility, other levels scale.
    CHECK(display_set_contrast(50,false) && panel.contrast==0x80);
    CHECK(display_set_contrast(50,true) && panel.contrast==0x20);
    CHECK(display_set_contrast(100,false) && panel.contrast==0xFF);
    s.dim=false;s.brightness=50;present(s);CHECK(panel.contrast==0x80);
    s.brightness=30;present(s);CHECK(panel.contrast==uint8_t((30*255+50)/100));
    s.dim=true;present(s);CHECK(panel.contrast==uint8_t(((30*255+50)/100)/4));
    s.dim=false;s.brightness=50;
    std::puts("PASS simulated OLED: addressing, page diff, dim/wake, brightness, display-off and failed transfer recovery");
}
