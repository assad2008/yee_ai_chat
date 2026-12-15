#pragma once
#include "driver/i2c_master.h"
#include "screen.hpp"
namespace yee {
bool open_screen(i2c_master_dev_handle_t dev);
// SSD1306 0xAE/0xAF.  While off, present() does no rendering or I2C traffic.
bool display_power(bool on);
bool display_on();
// Apply user brightness (1..100) and dim state immediately. 50% normal equals
// the historical 0x80 contrast; 50% dim equals 0x20.
bool display_set_contrast(int percent, bool dim);
void present(const ui::Screen& screen);
}
