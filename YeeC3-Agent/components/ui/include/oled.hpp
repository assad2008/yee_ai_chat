#pragma once
#include "driver/i2c_master.h"
#include "screen.hpp"
namespace yee {
bool open_screen(i2c_master_dev_handle_t dev);
// SSD1306 0xAE/0xAF.  While off, present() does no rendering or I2C traffic.
bool display_power(bool on);
bool display_on();
void present(const ui::Screen& screen);
}
