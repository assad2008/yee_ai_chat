#pragma once
#include "conversation.hpp"
#include <mutex>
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
void run_socket(Link& link,const std::string& uri,const std::string& headers,bool (*online)());
}
