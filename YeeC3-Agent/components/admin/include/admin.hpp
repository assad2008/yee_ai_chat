#pragma once
#include "diagnostics.hpp"
#include "control.hpp"
#include <cstddef>
namespace yee {
struct AdminHooks {
    Diagnostics (*status)()=nullptr;
    bool (*check)()=nullptr;
    bool (*maintenance)(bool)=nullptr;
    bool (*control)(const char* body,size_t length,char* out,size_t capacity,int* http_status)=nullptr;
    void (*control_status)(ControlStatus* out)=nullptr;
};
bool serve(const AdminHooks& hooks);
bool restart_requested();
void enable_config();
// Default web-admin account name shown on the device screen.
const char* admin_name();
}
