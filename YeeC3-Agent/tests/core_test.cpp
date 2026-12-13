#include "session.hpp"
#include "text_page.hpp"
#include "endpoint.hpp"
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>
using namespace yee;

#define CHECK(x) do { if (!(x)) { std::fprintf(stderr,"line %d: %s\n",__LINE__,#x); std::exit(1); } } while(0)
static Session session;
static Packet packet{};
static Pcm pcm{},out{};
static Result msg(const char* s) {
    return session.receive(1,reinterpret_cast<const uint8_t*>(s),std::strlen(s),true,10);
}
static void begin() {
    session.start(0);
    CHECK(msg(R"({"type":"hello_response","code":200})")==Result::Ok);
    CHECK(session.listening());
    CHECK(msg(R"({"type":"request_text","text":"西安天气"})")==Result::Ok);
    CHECK(session.phase()==Phase::Thinking);
    CHECK(msg(R"({"type":"agent.activity"})")==Result::Ok);
    CHECK(session.phase()==Phase::Thinking);
    CHECK(msg(R"({"type":"reply_text","text":"晴"})")==Result::Ok);
    CHECK(session.question()=="西安天气" && session.reply()=="晴");
}
static Result send(uint16_t seq) {
    encode(packet,pcm,seq,50);
    return session.receive(2,packet.data(),packet.size(),true,50);
}
int main() {
    auto first=page_of("一二三四五六七八一二三四五六七八一二三四五六七八西安",0);
    auto second=page_of("一二三四五六七八一二三四五六七八一二三四五六七八西安",1);
    CHECK(first.pages==2 && first.count==24 && second.count==2 && second.cells[0]==0x897f);
    CHECK(page_of("A😀B",0).cells[1]=='?');
    std::string url;
    CHECK(endpoint("https://host:9000/sub/ws/",false,url) && url=="wss://host:9000/sub/ws");
    CHECK(endpoint("http://192.168.1.2:8000",true,url) && url=="ws://192.168.1.2:8000/ws");
    for (auto s:{"https://","http://lan","https://u@h","https://h?token=t","https://h:99999","https://h\r\nX:"})
        CHECK(!endpoint(s,false,url));
    CHECK(!valid_token("") && !valid_token("a\r\nb") && valid_token("tmp-token"));
    encode(packet,pcm,1,0);
    CHECK(packet[0]==0xd5 && packet[1]==0xf0 && packet[12]==0xf3 && packet.size()==656);
    pcm[0]=-32768; pcm[1]=32767;
    encode(packet,pcm,65535,0x78563412);
    CHECK(packet[4]==0x12 && packet[7]==0x78);
    for (size_t n=0; n<=packet.size(); ++n) {
        begin();
        CHECK(session.receive(2,packet.data(),n,false,30)==Result::Ok);
        CHECK(session.receive(0,packet.data()+n,packet.size()-n,true,40)==Result::Ok);
        CHECK(!session.playback(out,41));
        CHECK(msg(R"({"type":"response.audio.done","mode":"mutil-chat"})")==Result::Ok);
        CHECK(session.playback(out,101) && out==pcm && session.played_ms()==20);
        CHECK(!session.playback(out,102) && session.phase()==Phase::Tail);
        session.tick(261); CHECK(!session.listening());
        session.tick(262); CHECK(session.listening());
    }
    begin();
    std::vector<uint8_t> joined;
    for (auto seq:{65535,0,1,2}) {
        encode(packet,pcm,seq,0);
        joined.insert(joined.end(),packet.begin(),packet.end());
    }
    CHECK(session.receive(2,joined.data(),joined.size(),true,20)==Result::Ok);
    CHECK(session.stats().gaps==0 && session.buffered()==4 && session.phase()==Phase::Play);
    for (int i=0;i<4;++i) CHECK(session.playback(out,20+i*20) && out==pcm);
    CHECK(session.playback(out,100) && out==Pcm{} && session.stats().underruns==1);
    CHECK(session.played_ms()==80);
    session.stop();
    CHECK(session.buffered()==0 && send(3)==Result::BadControl);
    begin();
    for (int i=0;i<40;++i) {
        pcm[0]=int16_t(i);
        CHECK(send(uint16_t(i))==Result::Ok);
    }
    CHECK(session.phase()==Phase::Play && session.buffered()==40);
    // A burst beyond the 800 ms FIFO must drop the oldest unplayed frame and
    // keep the turn alive instead of tearing the session down.
    pcm[0]=40;
    CHECK(send(40)==Result::Ok);
    CHECK(session.stats().dropped==1 && session.phase()==Phase::Play && session.buffered()==40);
    CHECK(session.playback(out,60) && out[0]==1);
    for (int i=0;i<12;++i) {
        pcm[0]=int16_t(41+i);
        CHECK(send(uint16_t(41+i))==Result::Ok);
    }
    CHECK(session.stats().dropped==12 && session.phase()==Phase::Play);
    CHECK(session.stats().gaps==0 && session.stats().received==53);
    begin();
    packet[12]^=1;
    for (int i=0;i<2;++i) CHECK(session.receive(2,packet.data(),packet.size(),true,30)==Result::Ok);
    CHECK(session.receive(2,packet.data(),packet.size(),true,30)==Result::BadCrc);
    begin();
    CHECK(session.receive(2,packet.data(),12,true,60)==Result::BadFrame);
    begin();
    packet[10]=0;
    CHECK(session.receive(2,packet.data(),packet.size(),true,60)==Result::BadFrame);
    begin();
    CHECK(msg(R"({"type":"agent.command","action":"show_weather"})")==Result::Ok);
    CHECK(session.show_weather() && session.phase()==Phase::Closed);
    session.start(0);
    CHECK(msg(R"({"type":"hello_response","code":403})")==Result::BadControl);
    session.start(0);
    CHECK(msg("not a message")==Result::BadControl);
    session.start(0);
    CHECK(session.receive(1,nullptr,4097,true,10)==Result::Overflow);
    session.start(0,true);
    CHECK(msg(R"({"type":"hello_response","code":200})")==Result::Ok);
    CHECK(!session.listening());
    session.tick(3010);
    CHECK(session.listening());
    session.start(0,true);
    CHECK(msg(R"({"type":"hello_response","code":200})")==Result::Ok);
    CHECK(msg(R"({"type":"reply_text","text":"欢迎"})")==Result::Ok);
    CHECK(send(1)==Result::Ok);
    CHECK(msg(R"({"type":"response.audio.done"})")==Result::Ok);
    CHECK(session.playback(out,30) && out==pcm);
    CHECK(!session.playback(out,50));
    session.tick(270);
    CHECK(session.listening());
    session.start(0xffffff00);
    session.tick(13000);
    CHECK(session.phase()==Phase::Fault);
    std::puts("PASS endpoint, CRC, 657 fragment splits, merged frames, sequence wrap, tail, limits, timeout");
}
