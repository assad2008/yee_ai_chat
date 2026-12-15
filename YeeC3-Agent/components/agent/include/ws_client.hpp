#pragma once
#include "conversation.hpp"
#include <mutex>
#include <cstddef>
namespace yee {
struct Link {
    Conversation call;
    std::mutex mutex;
    bool connected=false;
    bool audio_ready=false;
    bool checking=false;
};
using Lock=std::lock_guard<std::mutex>;
uint32_t now_ms();

// Callbacks keep the agent component free of hardware/storage dependencies.
// All callbacks are invoked from the network worker without link.mutex held.
struct ControlHooks {
    void* ctx=nullptr;
    bool (*accept)(void*,const ControlCommand&)=nullptr;
    bool (*take_result)(void*,char* out,size_t cap,uint32_t* epoch)=nullptr;
    void (*home)(void*,const HomeEvent&)=nullptr;
    size_t (*build_hello)(void*,char* out,size_t cap)=nullptr;
};

void run_socket(Link& link,const std::string& uri,const std::string& headers,bool (*online)(),
                const ControlHooks* hooks=nullptr);
}
