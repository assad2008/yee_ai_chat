#pragma once
#include "diagnostics.hpp"
namespace yee {
bool serve(Diagnostics (*status)(),bool (*check)(),bool (*maintenance)(bool));
bool restart_requested();
void enable_config();
// Default web-admin account name shown on the device screen.
const char* admin_name();
}
