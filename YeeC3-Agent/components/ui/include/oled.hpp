#pragma once
#include "driver/i2c_master.h"
#include "screen.hpp"
namespace yee {
bool open_screen(i2c_master_dev_handle_t dev);
void present(const ui::Screen& screen);
}
