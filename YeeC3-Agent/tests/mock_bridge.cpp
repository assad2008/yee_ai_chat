// Exchange timestamped WS messages with the in-process Python server test.
#include "session.hpp"
#include "probe.hpp"
#include <iterator>
#include <fstream>
#include <cmath>
#include <cstdio>
#include <string>
using namespace yee;
static Session s;
// 30 s of 20 ms playback on a virtual clock. The producer keeps a ~240 ms
// lead (4-frame refills when the queue drops below 12) and stops delivering
// for 400 ms at t=1 s, then releases the backlog at once. This mirrors the
// field case where every frame eventually arrives but playback still gaps.
static int simulate() {
    s.start(0);
    constexpr char hello[]=R"({"type":"hello_response","code":200,"capabilities":["turn_v1","text_delta_v1","cancel_v1","playback_report_v1"]})";
    constexpr char ask[]=R"({"type":"request_text","text":"sim","turn_id":1})";
    constexpr char done_msg[]=R"({"type":"response.audio.done","turn_id":1})";
    if (s.receive(1,reinterpret_cast<const uint8_t*>(hello),sizeof(hello)-1,true,1)!=Result::Ok) return 20;
    if (s.receive(1,reinterpret_cast<const uint8_t*>(ask),sizeof(ask)-1,true,2)!=Result::Ok) return 21;
    constexpr int total=1500;
    int sent=0;
    Pcm pcm{};
    Packet packet;
    auto feed=[&](uint32_t now) {
        for (int i=0;i<4 && sent<total;++i) {
            encode(packet,pcm,uint16_t(sent+1),now);
            s.receive(2,packet.data(),packet.size(),true,now);
            ++sent;
        }
    };
    for (int i=0;i<14;++i) {
        encode(packet,pcm,uint16_t(sent+1),0);
        s.receive(2,packet.data(),packet.size(),true,0);
        ++sent;
    }
    uint32_t t=0;
    int played=0, zeros=0;
    while (sent<total || s.buffered() || s.phase()==Phase::Play) {
        const bool paused=t>=1000 && t<1400;
        if (s.playback(pcm,t)) {
            if (s.phase()==Phase::Buffer) ++zeros; else ++played;
        }
        if (!paused && s.buffered()<12 && sent<total) feed(t);
        t+=20;
        if (t>40000) return 10; // deadlock guard
    }
    if (s.receive(1,reinterpret_cast<const uint8_t*>(done_msg),sizeof(done_msg)-1,true,t)!=Result::Ok)
        return 22;
    while (s.playback(pcm,t)) ++played,t+=20;
    s.tick(t+250);
    if (!s.listening()) return 11;
    const auto& a=s.stats();
    if (a.gaps || a.received!=uint32_t(total) || a.underruns<1) return 12;
    if (a.max_gap_ms<100 || a.max_gap_ms>260) return 13;
    PlaybackReport report{};
    if (!s.take_report(report) || report.turn!=1 || report.underruns!=a.underruns) return 14;
    std::printf("PASS simulate: received=%u played=%d silence_slots=%d underruns=%u "
                "gap_ms=%u max_gap_ms=%u drops=%u\n",
                a.received,played,zeros,a.underruns,a.gap_ms,a.max_gap_ms,a.dropped);
    return 0;
}
int main(int argc, char** argv) {
    if (argc==2 && std::string(argv[1])=="simulate") return simulate();
    if (argc!=3) return 1;
    if (std::string(argv[1])=="probe") {
        Probe p;
        for (int i=0;i<2;++i) {
            std::ifstream src(std::string(argv[2])+(i?".device":".health"),std::ios::binary);
            std::string json(std::istreambuf_iterator<char>{src},{});
            if (!parse_check(p,i==1,200,json.data(),json.size())) return 8;
        }
        return p.result==Check::Mock && p.authenticated && p.idle_s==5 && p.version[0] ? 0:9;
    }
    if (std::string(argv[1])=="make" || std::string(argv[1])=="make-v2") {
        std::ofstream file(argv[2],std::ios::binary);
        file << (std::string(argv[1])=="make-v2" ? kHello : kHelloLegacy) << '\n';
        for (int i=0; i<850; ++i) {
            Pcm pcm{};
            if (i%85<50)
                for (size_t j=0;j<pcm.size();++j)
                    pcm[j]=int16_t(7000*std::sin(2*3.14159265*440*(i*pcm.size()+j)/16000));
            Packet p;
            encode(p,pcm,uint16_t(i+1),uint32_t(i*20));
            file.write(reinterpret_cast<const char*>(p.data()),p.size());
        }
        return file.good()?0:2;
    }
    std::ifstream in(argv[2],std::ios::binary);
    const bool greeting=std::string(argv[1])=="greeting";
    s.start(0,greeting);
    int turns=0, played=0;
    uint32_t t=0;
    std::ofstream audio(std::string(argv[2])+".pcm",std::ios::binary);
    for (;;) {
        int op=in.get();
        if (op<0) break;
        int lo=in.get(), hi=in.get();
        if (lo<0 || hi<0) return 3;
        std::string body(size_t(lo+256*hi),0);
        if (!in.read(body.data(),body.size())) return 4;
        auto* p=reinterpret_cast<const uint8_t*>(body.data());
        if (s.receive(uint8_t(op),p,1,false,t)!=Result::Ok ||
            s.receive(0,p+1,body.size()-1,true,t)!=Result::Ok) return 5;
        if (s.phase()==Phase::Drain) {
            Pcm pcm;
            while (s.playback(pcm,t)) {
                audio.write(reinterpret_cast<const char*>(pcm.data()),sizeof(pcm));
                ++played;
                t+=20;
            }
            t+=250;
            s.tick(t);
            if (!s.listening() || ((!greeting || turns>0) && s.question().empty()) || s.reply().empty()) return 6;
            ++turns;
        }
    }
    // A greeting has its own reply_text timing origin and completed playback.
    const int expected_turns=greeting?11:10;
    if (turns!=expected_turns || s.stats().turns!=unsigned(expected_turns) ||
        played!=expected_turns*35 || s.stats().gaps || !audio.good()) {
        std::fprintf(stderr,"turns=%d timed=%u played=%d gaps=%u\n",
            turns,unsigned(s.stats().turns),played,unsigned(s.stats().gaps));
        return 7;
    }
    return 0;
}
