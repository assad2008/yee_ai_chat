#include "ws_client.hpp"
#include "agent_tls.hpp"
#include "esp_crt_bundle.h"
#include "esp_log.h"
#include "esp_websocket_client.h"
#include "esp_timer.h"
#include "lwip/sockets.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include <cstdio>
#include <cstring>

namespace yee {
uint32_t now_ms() { return uint32_t(esp_timer_get_time()/1000); }
namespace {
struct SocketContext {
    Link& link;
    esp_transport_handle_t ws=nullptr;
    bool resume_attempted=false,connected=false;
    // The external WebSocket transport owns only its own frame buffers.
    // network_worker keeps the TLS parent exclusively until client_destroy.
    ~SocketContext() {
        if (ws) {
            esp_transport_destroy(ws);
            agent_tls().finish(connected);
        }
    }
    bool setup(const std::string& uri,const std::string& headers) {
        auto tls=agent_tls().prepare(uri);
        if (!tls) return false;
        resume_attempted=agent_tls().has_session();
        ws=esp_transport_ws_init(tls);
        if (!ws) { agent_tls().finish(false); return false; }
        const auto path=uri.find('/',6); // normalized wss://host[:port][/prefix]/ws
        if (path==std::string::npos) return false;
        esp_transport_ws_config_t config{};
        config.ws_path=uri.c_str()+path;
        config.headers=headers.c_str();
        config.propagate_control_frames=true;
        return esp_transport_set_default_port(ws,443)==ESP_OK &&
            esp_transport_ws_set_config(ws,&config)==ESP_OK;
    }
};
void socket_event(void* arg,esp_event_base_t,int32_t id,void* data) {
    auto& ctx=*static_cast<SocketContext*>(arg);
    auto& link=ctx.link;
    if (id==WEBSOCKET_EVENT_CONNECTED && ctx.ws) {
        const int fd=esp_transport_get_socket(ctx.ws);
        const int enabled=1;
        if (fd<0 || setsockopt(fd,IPPROTO_TCP,TCP_NODELAY,&enabled,sizeof(enabled))!=0)
            ESP_LOGW("voice","TCP_NODELAY unavailable");
        agent_tls().connected();
    }
    Lock lock(link.mutex);
    auto& call=link.call;
    if (!call.active()) return;
    if (id==WEBSOCKET_EVENT_CONNECTED) {
        link.connected=ctx.connected=true;
        call.upgraded(now_ms(),ctx.resume_attempted);
        return;
    }
    if (id==WEBSOCKET_EVENT_DISCONNECTED || id==WEBSOCKET_EVENT_CLOSED || id==WEBSOCKET_EVENT_ERROR) {
        // A drop after the WebSocket upgrade is a transient transport failure
        // and may retry; a failed upgrade (token/HTTP) never reached CONNECTED
        // and must not reopen the microphone automatically.
        const bool upgraded=link.connected;
        link.connected=false;
        call.fail(upgraded?Failure::Lost:Failure::Connect,now_ms());
        return;
    }
    if (id!=WEBSOCKET_EVENT_DATA) return;
    auto* e=static_cast<esp_websocket_event_data_t*>(data);
    if (!e || e->data_len<0 || (e->data_len && !e->data_ptr) || e->payload_offset<0 ||
        e->payload_len<e->data_len || e->payload_offset>e->payload_len-e->data_len) {
        call.fail(Failure::Protocol,now_ms());
        return;
    }
    if (e->op_code==8) {
        // A peer close (including policy refusal) must not reopen the microphone.
        if (e->data_len>=2 && uint8_t(e->data_ptr[0])==3 && uint8_t(e->data_ptr[1])==232)
            call.cancel();
        else call.fail(Failure::Connect,now_ms());
        return;
    }
    if (e->op_code>=8) return;
    const bool end=e->fin && e->payload_offset+e->data_len==e->payload_len;
    call.receive(e->payload_offset?0:e->op_code,
        reinterpret_cast<const uint8_t*>(e->data_ptr),e->data_len,end,now_ms());
}
} // namespace

void run_socket(Link& link,const std::string& uri,const std::string& headers,bool (*online)(),
                const ControlHooks* hooks) {
    auto fail=[&](Failure reason) {
        Lock lock(link.mutex);
        link.call.fail(reason,now_ms());
    };
    {
        Lock lock(link.mutex);
        if (!link.call.active()) return;
        link.connected=false;
    }
    esp_websocket_client_config_t cfg{};
    cfg.uri=uri.c_str();
    cfg.headers=headers.c_str();
    cfg.disable_auto_reconnect=true;
    cfg.network_timeout_ms=5000;
    cfg.ping_interval_sec=10;
    cfg.pingpong_timeout_sec=15;
    cfg.buffer_size=1536;
    cfg.task_stack=8192;
    cfg.task_prio=6;
    SocketContext context{link};
    if (uri.rfind("wss://",0)==0) {
        cfg.crt_bundle_attach=esp_crt_bundle_attach;
        if (context.setup(uri,headers)) cfg.ext_transport=context.ws;
        else { fail(Failure::Connect); return; }
    }
    auto client=esp_websocket_client_init(&cfg);
    if (!client) { fail(Failure::Connect); return; }
    if (esp_websocket_register_events(client,WEBSOCKET_EVENT_ANY,socket_event,&context)!=ESP_OK ||
        esp_websocket_client_start(client)!=ESP_OK) {
        esp_websocket_client_destroy(client);
        fail(Failure::Connect);
        return;
    }
    bool sent_hello=false;
    uint16_t sequence=0;
    uint32_t last_send=0;
    bool pacing=false;
    Packet packet;
    Pcm pcm;
    for (;;) {
        if (!online()) { fail(Failure::Offline); break; }
        bool hello=false,send=false,cancel=false,report_ready=false,active=false;
        bool have_command=false,have_home=false;
        uint32_t time=0, epoch=0, cancel_id=0;
        PlaybackReport report{};
        ControlCommand command{};
        HomeEvent home{};
        {
            Lock lock(link.mutex);
            auto& call=link.call;
            call.tick(now_ms());
            have_home=call.session.take_home_event(home);
            active=call.active();
            if (active) {
                cancel=call.session.cancel_pending();
                if (cancel) cancel_id=call.session.turn_id();
                hello=link.connected && !sent_hello;
                epoch=call.epoch();
                if (call.session.take_command(command)) {
                    command.epoch=epoch;
                    have_command=true;
                }
                // One report per completed reply; never let a diagnostic write
                // turn into a second retry path. A failure here is ignored.
                report_ready=call.session.report_capable() &&
                    call.session.take_report(report);
                // Never burst a backlog of old samples after a slow network write.
                const auto current=now_ms();
                if (!call.session.listening()) pacing=false;
                else if (sent_hello && (!pacing || current-last_send>=kFrameMs-2))
                    send=call.mic.take(pcm,current,time);
            }
        }
        if (have_home && hooks && hooks->home) hooks->home(hooks->ctx,home);
        if (!active) break;
        if (have_command && hooks && hooks->accept) hooks->accept(hooks->ctx,command);
        // Send control results with the same single writer as audio/control.
        if (hooks && hooks->take_result) {
            for (;;) {
                char result[720];
                uint32_t result_epoch=0;
                if (!hooks->take_result(hooks->ctx,result,sizeof(result),&result_epoch)) break;
                bool writable=false;
                {
                    Lock lock(link.mutex);
                    writable=link.call.active() && link.call.epoch()==result_epoch;
                }
                if (!writable || !sent_hello) continue;
                const size_t length=std::strlen(result);
                if (esp_websocket_client_send_text(client,result,length,pdMS_TO_TICKS(200))!=int(length)) {
                    fail(Failure::Lost);
                    goto finished;
                }
            }
        }
        if (report_ready) {
            char json[384];
            const int n=std::snprintf(json,sizeof(json),
                R"({"type":"playback.report","turn_id":%u,"first_queue_ms":%u,"first_play_ms":%u,"first_play_valid":%s,"timing_origin":"%s","playback_done_ms":%u,"underruns":%u,"gap_ms":%u,"max_gap_ms":%u,"drops":%u,"low_water":%u,"resume_water":%u})",
                unsigned(report.turn),unsigned(report.first_queue_ms),
                unsigned(report.first_play_ms),report.has_first_play?"true":"false",
                report.request_origin?"request_text":"reply_text",
                unsigned(report.done_ms),unsigned(report.underruns),
                unsigned(report.gap_ms),unsigned(report.max_gap_ms),
                unsigned(report.drops),unsigned(report.low_water),
                unsigned(report.resume_water));
            // snprintf returns the would-be length; never send truncated JSON.
            if (n>0 && size_t(n)<sizeof(json)) {
                esp_websocket_client_send_text(client,json,size_t(n),
                                               pdMS_TO_TICKS(100));
            }
        }
        if (cancel) {
            char message[64];
            const int n=cancel_id
                ? std::snprintf(message,sizeof(message),
                    R"({"type":"turn.cancel","turn_id":%u})",unsigned(cancel_id))
                : std::snprintf(message,sizeof(message),R"({"type":"turn.cancel"})");
            const size_t length=n>0 && size_t(n)<sizeof(message)
                ? size_t(n) : sizeof(message)-1;
            if (esp_websocket_client_send_text(client,message,length,
                                               pdMS_TO_TICKS(200))!=int(length)) {
                fail(Failure::Lost); break;
            }
            {
                Lock lock(link.mutex);
                link.call.session.cancel_sent();
            }
            continue;
        }
        if (hello) {
            char hello_buffer[700];
            const char* hello_text=kHello;
            size_t n=sizeof(kHello)-1;
            if (hooks && hooks->build_hello) {
                const size_t built=hooks->build_hello(hooks->ctx,hello_buffer,sizeof(hello_buffer));
                if (built && built<sizeof(hello_buffer)) { hello_text=hello_buffer; n=built; }
            }
            if (esp_websocket_client_send_text(client,hello_text,n,pdMS_TO_TICKS(1000))!=int(n)) {
                fail(Failure::Connect); break;
            }
            sent_hello=true;
        } else if (send) {
            encode(packet,pcm,uint16_t(sequence+1),time);
            {
                Lock lock(link.mutex);
                if (link.call.epoch()!=epoch || !link.call.session.listening()) continue;
            }
            ++sequence;
            pacing=true;
            last_send=now_ms();
            int n=esp_websocket_client_send_bin(client,reinterpret_cast<const char*>(packet.data()),
                                               packet.size(),pdMS_TO_TICKS(120));
            if (n!=int(packet.size())) { fail(Failure::Lost); break; }
        } else vTaskDelay(pdMS_TO_TICKS(pacing?2:5));
    }
finished:
    bool interrupted;
    {
        Lock lock(link.mutex);
        interrupted=link.call.interrupted();
    }
    if (esp_websocket_client_is_connected(client)) {
        constexpr char stop[]=R"({"type":"interrupt"})";
        if (interrupted && sent_hello)
            esp_websocket_client_send_text(client,stop,sizeof(stop)-1,pdMS_TO_TICKS(100));
        esp_websocket_client_close(client,pdMS_TO_TICKS(500));
    }
    // A new connection is not scheduled until all old callbacks have stopped.
    esp_websocket_client_destroy(client);
}
} // namespace yee
