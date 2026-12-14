#include "diagnostics.hpp"
#include "endpoint.hpp"
#include <cstdio>
#include <cstdlib>
#include <cstring>

using namespace yee;
#define CHECK(x) do { if (!(x)) { std::fprintf(stderr,"line %d: %s\n",__LINE__,#x); std::exit(1); } } while(0)
static Conversation call;
static void event(const char* text,uint32_t now) {
    call.receive(1,reinterpret_cast<const uint8_t*>(text),std::strlen(text),true,now);
}
static void hello(uint32_t now) {
    event(R"({"type":"hello_response","code":200})",now);
    CHECK(call.session.listening());
}
static void hello_v2(uint32_t now) {
    event(R"({"type":"hello_response","code":200,"capabilities":["turn_v1","text_delta_v1","cancel_v1"]})",now);
    CHECK(call.session.listening());
    CHECK(call.session.text_delta() && call.session.cancel_capable());
}
static void start(uint32_t now) {
    call.press(now);
    CHECK(call.begin(now,true,true,false));
    hello(now+1);
}
static void queue_test() {
    CaptureQueue q;
    Pcm pcm{};
    uint32_t t=0;
    q.reset();
    for (int i=0;i<4;++i) CHECK(q.capture(pcm,10));
    CHECK(!q.take(pcm,10,t));
    for (int i=0;i<12;++i) {
        pcm[0]=i;
        CHECK(q.capture(pcm,20*i));
    }
    CHECK(q.drops()==4 && q.peak()==8);
    CHECK(q.take(pcm,220,t) && t==80 && pcm[0]==4);
    CHECK(!q.take(pcm,380,t) && q.drops()==11);
    q.reset();
    for (int i=0;i<16;++i) CHECK(q.capture(pcm,i*20));
    CHECK(!q.capture(pcm,320) && q.drops()==5);
    q.clear();
    CHECK(q.stale_frames()==4);
    CHECK(!q.take(pcm,321,t));
    for(int i=0;i<5;++i) CHECK(q.capture(pcm,0xfffffff0));
    CHECK(q.take(pcm,4,t) && t==0xfffffff0);
}
static void connection_test() {
    start(1000);
    Pcm pcm{};
    for (int i=0;i<8;++i) CHECK(call.mic.capture(pcm,1100));
    auto old=call.epoch();
    event(R"({"type":"request_text","text":"hello"})",1110);
    uint32_t stamp;
    CHECK(!call.mic.take(pcm,1111,stamp) && call.epoch()!=old);
    event(R"({"type":"reply_text","text":"ok"})",1130);
    Packet packet;
    for (int i=0;i<4;++i) {
        encode(packet,pcm,i,0);
        call.receive(2,packet.data(),packet.size(),true,1140+i);
    }
    CHECK(call.session.playback(pcm,1150));
    const auto data=inspect(call,{},true);
    CHECK(data.audio.first_audio_ms==30 && data.audio.first_play_ms==40 && data.buffered==3);
    call.press(1600);
    CHECK(call.interrupted() && call.pending() && !call.session.buffered());
    event(R"({"type":"response.audio.done"})",1610);
    CHECK(call.pending() && call.begin(1650,true,true,false));
    hello(1670);
    CHECK(call.repeat() && call.session.question().empty());
    call.press(1700);
    CHECK(!call.busy() && !call.begin(5000,true,true,false));
    start(6000);
    call.fail(Failure::Lost,6100);
    CHECK(call.pending() && !call.begin(7099,true,true,false));
    CHECK(call.begin(7100,true,true,false));
    hello(7110);
    call.fail(Failure::Lost,7200);
    CHECK(!call.begin(10099,true,true,false) && call.begin(10100,true,true,false));
    hello(10110);
    call.fail(Failure::Lost,10200);
    CHECK(!call.busy() && call.retries()==2);
    start(12000);
    call.fail(Failure::Offline,12100);
    CHECK(!call.begin(13500,false,true,false));
    CHECK(!call.begin(27100,true,true,false) && !call.busy());
    start(29000);
    call.fail(Failure::Lost,29100);
    call.press(29700);
    CHECK(!call.begin(31500,true,true,false));
    start(32000);
    event(R"({"type":"agent.command","action":"end_session"})",32500);
    call.fail(Failure::Lost,32600);
    CHECK(!call.busy() && call.failure()==Failure::None);
    call.press(34000);
    CHECK(!call.begin(34000,true,false,true) && call.failure()==Failure::Clock);
    call.press(35000);
    CHECK(call.begin(35000,true,true,true));
    event(R"({"type":"hello_response","code":403})",35001);
    CHECK(!call.busy() && call.failure()==Failure::Protocol);
    start(37000);
    call.tick(73000);
    CHECK(!call.busy() && call.failure()==Failure::None);
    start(0xfffff000);
    call.fail(Failure::Lost,0xffffff00);
    CHECK(call.begin(800,true,true,false));
    call.fail(Failure::Connect,801);
    CHECK(!call.busy());
    // A transport drop after the upgrade but before hello is transient and
    // follows the 1 s retry schedule; an auth refusal stays final.
    call.press(110000);
    CHECK(call.begin(110000,true,true,false));
    call.fail(Failure::Lost,110010);
    CHECK(call.pending());
    CHECK(!call.begin(110999,true,true,false));
    CHECK(call.begin(111100,true,true,false));
    call.fail(Failure::Connect,111110);
    CHECK(!call.busy());
}
static void streaming_test() {
    call.press(40000);
    CHECK(call.begin(40000,true,true,false));
    hello_v2(40001);
    Pcm pcm{};
    event(R"({"type":"request_text","text":"hello"})",40010);
    event(R"({"type":"response.text.delta","turn_id":1,"seq":1,"text":"你"})",40020);
    Packet packet;
    for (int i=0;i<4;++i) {
        encode(packet,pcm,i,0);
        call.receive(2,packet.data(),packet.size(),true,40030+i);
    }
    CHECK(call.session.playback(pcm,40040));
    event(R"({"type":"response.text.delta","turn_id":1,"seq":2,"text":"好"})",40050);
    // A duplicated seq is ignored instead of appending the same glyph twice.
    event(R"({"type":"response.text.delta","turn_id":1,"seq":2,"text":"好"})",40050);
    event(R"({"type":"response.text.done","turn_id":1,"seq":2})",40051);
    event(R"({"type":"response.audio.done","turn_id":1})",40060);
    CHECK(call.session.tail_ms()==120);
    while (call.session.playback(pcm,40070)) {}
    CHECK(call.session.reply()=="你好");
    call.tick(40300);
    CHECK(call.session.listening());
}
static void tail_test() {
    call.cancel();
    call.press(60000);
    CHECK(call.begin(60000,true,true,false));
    hello_v2(60001);
    Pcm loud{};
    for (auto& sample:loud) sample=12000;
    event(R"({"type":"request_text","text":"hello"})",60010);
    event(R"({"type":"response.text.delta","turn_id":1,"seq":1,"text":"好"})",60020);
    Packet packet;
    for (int i=0;i<4;++i) {
        encode(packet,loud,i,0);
        call.receive(2,packet.data(),packet.size(),true,60030+i);
    }
    CHECK(call.session.playback(loud,60040));
    event(R"({"type":"response.audio.done","turn_id":1})",60060);
    CHECK(call.session.tail_ms()==160);
    while (call.session.playback(loud,60070)) {}
    call.tick(60219);
    CHECK(call.session.phase()==Phase::Tail);
    call.tick(60240);
    CHECK(call.session.listening());
    // RX DMA backlog from playback is dropped before the next upload.
    CHECK(call.mic.clears(ClearReason::PlaybackEnd)==1);
    CHECK(call.mic.stale_frames()==4);
}
static void cancel_test() {
    call.cancel();
    call.press(50000);
    CHECK(call.begin(50000,true,true,false));
    hello_v2(50001);
    Pcm pcm{};
    event(R"({"type":"request_text","text":"hello"})",50010);
    event(R"({"type":"response.text.delta","turn_id":1,"seq":1,"text":"你"})",50020);
    Packet packet;
    for (int i=0;i<4;++i) {
        encode(packet,pcm,i,0);
        call.receive(2,packet.data(),packet.size(),true,50030+i);
    }
    CHECK(call.session.playback(pcm,50040));
    call.press(50500);
    CHECK(call.session.phase()==Phase::Cancel);
    CHECK(call.session.cancel_pending() && call.session.cancel_capable());
    CHECK(!call.interrupted() && !call.pending() && !call.repeat() && !call.session.buffered());
    call.session.cancel_sent();
    CHECK(!call.session.cancel_pending());
    Packet old;
    encode(old,pcm,99,0);
    call.receive(2,old.data(),old.size(),true,50510);
    CHECK(call.session.phase()==Phase::Cancel);
    event(R"({"type":"turn.cancelled","turn_id":1})",50120);
    CHECK(call.session.listening());
    CHECK(!call.interrupted() && !call.pending() && !call.repeat());
    call.tick(50300);
    CHECK(call.session.listening());
}
static void per_turn_peak_test() {
    call.cancel();
    call.press(70000);
    CHECK(call.begin(70000,true,true,false));
    hello_v2(70001);
    Pcm loud{};
    for (auto& sample:loud) sample=12000;
    event(R"({"type":"request_text","text":"loud","turn_id":1})",70010);
    Packet packet;
    for (int i=0;i<2;++i) {
        encode(packet,loud,i,0);
        call.receive(2,packet.data(),packet.size(),true,70020+i);
    }
    event(R"({"type":"response.audio.done","turn_id":1})",70040);
    CHECK(call.session.tail_ms()==160);
    uint32_t t=70060;
    Pcm pcm{};
    while (call.session.playback(pcm,t)) t+=20;
    call.tick(t+200);
    CHECK(call.session.listening());
    // Same connection, next turn is quiet: only its own peak decides the tail.
    Pcm soft{};
    for (auto& sample:soft) sample=1000;
    event(R"({"type":"request_text","text":"soft","turn_id":2})",t+400);
    for (int i=0;i<2;++i) {
        encode(packet,soft,i,0);
        call.receive(2,packet.data(),packet.size(),true,t+410+i);
    }
    event(R"({"type":"response.audio.done","turn_id":2})",t+430);
    CHECK(call.session.tail_ms()==120);
}
static void playback_gap_test() {
    call.cancel();
    call.press(71000);
    CHECK(call.begin(71000,true,true,false));
    event(R"({"type":"hello_response","code":200,"capabilities":["turn_v1","text_delta_v1","cancel_v1","playback_report_v1"]})",71001);
    event(R"({"type":"request_text","text":"gap","turn_id":1})",71010);
    Pcm pcm{};
    Packet packet;
    for (int i=0;i<2;++i) {
        encode(packet,pcm,i,0);
        call.receive(2,packet.data(),packet.size(),true,71020+i);
    }
    CHECK(call.session.phase()==Phase::Play);
    uint32_t t=71030;
    CHECK(call.session.playback(pcm,t) && call.session.playback(pcm,t+20));
    // No more queued audio: playback reports an underrun and starts a gap.
    CHECK(call.session.playback(pcm,t+40));
    CHECK(call.session.phase()==Phase::Buffer);
    // 400 ms later two frames arrive; the first real frame closes the gap.
    for (int i=0;i<2;++i) {
        encode(packet,pcm,i,0);
        call.receive(2,packet.data(),packet.size(),true,71470+i);
    }
    CHECK(call.session.playback(pcm,71500));
    CHECK(call.session.stats().gap_ms>=400);
    CHECK(call.session.stats().max_gap_ms>=400);
    event(R"({"type":"response.audio.done","turn_id":1})",71520);
    uint32_t done_now=71530;
    while (call.session.playback(pcm,done_now)) done_now+=20;
    call.tick(done_now+200); // Tail -> Listen completes the turn
    CHECK(call.session.listening());
    PlaybackReport report{};
    CHECK(call.session.take_report(report));
    CHECK(report.turn==1 && report.underruns==1);
    CHECK(report.gap_ms>=400 && report.max_gap_ms>=400);
    CHECK(report.done_ms>=500);
    CHECK(!call.session.take_report(report)); // one report per turn
}
static void fragment_cancel_test() {
    call.cancel();
    call.press(72000);
    CHECK(call.begin(72000,true,true,false));
    hello_v2(72001);
    event(R"({"type":"request_text","text":"hello","turn_id":1})",72010);
    const char message[]=R"({"type":"response.text.delta","turn_id":1,"text":"这是一段很长的字幕"})";
    const size_t split=sizeof(message)/2;
    call.receive(1,reinterpret_cast<const uint8_t*>(message),split,false,72020);
    CHECK(call.failure()==Failure::None);
    CHECK(call.session.request_cancel(72030));
    CHECK(call.session.phase()==Phase::Cancel);
    // The continuation of the half-received message must be discarded to FIN,
    // not classified as a new control message.
    call.receive(0,reinterpret_cast<const uint8_t*>(message)+split,
                 sizeof(message)-1-split,true,72040);
    CHECK(call.failure()==Failure::None);
    CHECK(call.session.phase()==Phase::Cancel);
    event(R"({"type":"turn.cancelled","turn_id":1})",72050);
    CHECK(call.session.listening());
    // A late confirmation for the old turn must not stop the next one.
    event(R"({"type":"request_text","text":"second","turn_id":2})",72060);
    CHECK(call.session.phase()==Phase::Thinking);
    event(R"({"type":"turn.cancelled","turn_id":1})",72070);
    CHECK(call.session.phase()==Phase::Thinking);
}
static void finalizing_state_test() {
    call.cancel();
    call.press(73000);
    CHECK(call.begin(73000,true,true,false));
    hello_v2(73001);
    const auto epoch=call.epoch();
    event(R"({"type":"turn.state","turn_id":1,"state":"finalizing"})",73010);
    CHECK(call.session.recognizing());
    CHECK(!call.session.listening());
    CHECK(call.epoch()!=epoch); // capture taken before commit is dropped
    Pcm pcm{};
    Packet packet;
    encode(packet,pcm,1,0);
    call.receive(2,packet.data(),packet.size(),true,73015);
    CHECK(call.failure()==Failure::None);
    CHECK(call.session.recognizing());
    event(R"({"type":"request_text","text":"hello","turn_id":1})",73020);
    CHECK(call.session.phase()==Phase::Thinking);
    event(R"({"type":"turn.state","turn_id":1,"state":"listening"})",73030);
    CHECK(!call.session.listening()); // state must not open the microphone
    CHECK(call.session.phase()==Phase::Thinking);
}
static void idle_negotiation_test() {
    call.cancel();
    call.press(74000);
    CHECK(call.begin(74000,true,true,false));
    event(R"({"type":"hello_response","code":200,"idle_timeout_s":10,"capabilities":["turn_v1"]})",74001);
    CHECK(call.session.idle_ms()==10000);
    call.tick(83999);
    CHECK(call.active());
    call.tick(84002);
    CHECK(!call.active());
}
static void sequence_wrap_test() {
    call.cancel();
    call.press(75000);
    CHECK(call.begin(75000,true,true,false));
    hello_v2(75001);
    event(R"({"type":"request_text","text":"wrap","turn_id":1})",75010);
    Pcm pcm{};
    Packet packet;
    encode(packet,pcm,65535,0);
    call.receive(2,packet.data(),packet.size(),true,75020);
    encode(packet,pcm,0,0);
    call.receive(2,packet.data(),packet.size(),true,75021);
    CHECK(call.failure()==Failure::None);
    CHECK(call.session.stats().gaps==0);
    encode(packet,pcm,3,0);
    call.receive(2,packet.data(),packet.size(),true,75022);
    CHECK(call.session.stats().gaps==1);
}
static void probe_test() {
    std::string url;
    CHECK(endpoint("wss://host:8080/a/ws/",false,url) && url=="wss://host:8080/a/ws");
    CHECK(service_root(url)=="https://host:8080/a");
    CHECK(endpoint("ws://localhost/ws/ws",true,url) && url=="ws://localhost/ws");
    CHECK(service_root(url)=="http://localhost");
    CHECK(!endpoint("ws://host",false,url));
    CHECK(!endpoint("https://host//ws",false,url));
    Probe p;
    auto parse=[&](bool device,int status,const char* body) {
        return parse_check(p,device,status,body,std::strlen(body));
    };
    CHECK(!parse(false,200,"{}") && p.result==Check::Format);
    CHECK(!parse(false,200,R"({"ok":false,"mock_pipeline":true})") && p.result==Check::Storage);
    CHECK(!parse(false,302,"") && p.result==Check::Http);
    CHECK(parse(false,200,R"({"ok":true,"mock_pipeline":false,"idle_timeout_s":33,"version":"1.10.0"})"));
    CHECK(p.idle_s==33 && !p.authenticated);
    CHECK(std::strcmp(p.version,"1.10.0")==0);
    CHECK(!parse(true,401,"{}") && p.result==Check::Auth);
    CHECK(!parse(true,200,"{}junk") && p.result==Check::Format);
    CHECK(parse(true,200,R"({"configured":false,"nls_configured":false,"llm_configured":true})"));
    CHECK(p.result==Check::Unconfigured && !p.nls && p.llm);
    CHECK(parse(true,200,R"({"configured":true,"nls_configured":true,"llm_configured":true})"));
    CHECK(p.result==Check::Ready);
    CHECK(std::strcmp(p.version,"1.10.0")==0); // /device may omit version
}
int main() {
    queue_test();
    connection_test();
    streaming_test();
    tail_test();
    cancel_test();
    per_turn_peak_test();
    playback_gap_test();
    fragment_cancel_test();
    finalizing_state_test();
    idle_negotiation_test();
    sequence_wrap_test();
    probe_test();
    std::puts("PASS capture age, stale DMA, cancellation, bounded recovery, timing, "
              "per-turn peak, playback gaps, fragment cancel, finalizing, idle, checks");
}
