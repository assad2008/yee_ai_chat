// Exchange timestamped WS messages with the in-process Python server test.
#include "session.hpp"
#include "probe.hpp"
#include <iterator>
#include <fstream>
#include <cmath>
#include <string>
using namespace yee;
static Session s;
int main(int argc, char** argv) {
    if (argc!=3) return 1;
    if (std::string(argv[1])=="probe") {
        Probe p;
        for (int i=0;i<2;++i) {
            std::ifstream src(std::string(argv[2])+(i?".device":".health"),std::ios::binary);
            std::string json(std::istreambuf_iterator<char>{src},{});
            if (!parse_check(p,i==1,200,json.data(),json.size())) return 8;
        }
        return p.result==Check::Mock && p.authenticated && p.idle_s==5 ? 0:9;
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
    return turns==(greeting?11:10) && s.stats().turns==10 && played==(greeting?385:350) && !s.stats().gaps && audio.good()?0:7;
}
