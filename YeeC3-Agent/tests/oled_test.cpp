#include "screen.hpp"
#include "text_page.hpp"
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <fstream>
using namespace yee;
using namespace yee::ui;
#define CHECK(x) do { if (!(x)) { std::fprintf(stderr,"line %d: %s\n",__LINE__,#x); std::exit(1); } } while(0)
int main(int argc,char** argv) {
#ifdef YEE_NO_FONT
    CHECK(!has_font());
#endif
    Diagnostics d{};
    d.ready=true;
    CHECK(choose_view(d,true,false)==View::AgentSetup);
    d.service.result=Check::Running;
    CHECK(choose_view(d,true,false)==View::Check);
    d.service.result=Check::Auth;
    CHECK(choose_view(d,true,false)==View::AgentSetup);
    d.service.result=Check::Ready;
    CHECK(choose_view(d,true,false)==View::Clock);
    CHECK(choose_view(d,true,true)==View::Device);
    CHECK(choose_view(d,false,true)==View::Error);
    d.phase=Phase::Listen;
    CHECK(choose_view(d,true,true)==View::Listen);
    d.pending=true;
    d.error=Failure::Lost;
    CHECK(choose_view(d,false,true)==View::Retry);
    Pcm pcm{};
    CHECK(input_level(pcm)==0);
    pcm[0]=-32768;
    CHECK(input_level(pcm)==12);
    auto page=page_of("今天是星期六啊呀，去骑车吧。",0);
    CHECK(page.lengths[0]==7 && page.cells[page.lengths[0]]!=0xff0c);
    CHECK(page_of("1234567890abcdef\n中文",0).lengths[1]==2);
    CHECK(page_of("一二三四五六七Hello",0).lengths[1]==5);
    CHECK(page_of(std::string(4096,'z'),0).pages==86);
    Screen s;
    s.now=820;s.month=12;s.day=12;s.weekday=6;s.hour=21;s.minute=38;
    s.volume=35;s.rssi=-62;s.online=true;
    Frame frame{},last{};
    std::ofstream output;
    if (argc==2) { output.open(argv[1],std::ios::binary); CHECK(output.good()); }
    auto show=[&](View v) {
        s.view=v;
        render(frame,s);
        CHECK(std::any_of(frame.begin(),frame.end(),[](auto x){return x;}));
        if (output.is_open()) output.write(reinterpret_cast<const char*>(frame.data()),frame.size());
        last=frame;
        render(frame,s);
        CHECK(frame==last);
    };
    show(View::Clock);
    s.level=8;s.elapsed=3200;
    show(View::Listen);
    s.mic_ready=false;
    render(frame,s);
    CHECK(frame!=last);
    s.mic_ready=true;
    render(frame,s);
    CHECK(frame==last);
    s.caption="明天几点日出？";
    show(View::Think);
    s.elapsed=2400;s.played_ms=1460;
    s.caption="西安明天早上七点四十分日出，记得提前出门，注意保暖。";
    show(View::Answer);
    s.caption="早上好！";
    show(View::Answer);
    s.primary="192.168.10.58";s.secondary="admin";
    show(View::Device);
    s.primary="YEEAI-7BC2";s.secondary="31E48F672D0A";
    show(View::Hotspot);
    s.primary="192.168.4.1";s.secondary="admin";
    show(View::Setup);
    s.error=Failure::Connect;
    show(View::AgentSetup);
    show(View::Boot);
    show(View::Retry);
    s.caption="Wi-Fi 连接成功\n现在是 21:38。";
    show(View::Answer);
    for (unsigned i=0;i<24;++i) {
        s.hour=i;
        for (unsigned j=0;j<60;++j) { s.minute=j; s.view=View::Clock; render(frame,s); }
    }
    for (auto v:{View::Join,View::Trial,View::Rollback,View::NoNetwork,View::StorageError,
                 View::WebError,View::Saved,View::Check,View::Connect,View::Greeting}) {
        s.view=v; render(frame,s); CHECK(frame!=Frame{});
    }
    std::printf("PASS OLED 128x64, 1440 clock values, state priority, UTF-8 layout, level, Chinese=%d\n",has_font());
}
