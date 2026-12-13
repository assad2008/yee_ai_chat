#pragma once
#include <cstdint>
#include <cstddef>
// Only picked up by the host OLED test target.
struct SimulatedPanel;
using i2c_master_dev_handle_t=SimulatedPanel*;
constexpr int ESP_OK=0;
int i2c_master_transmit(i2c_master_dev_handle_t,const uint8_t*,size_t,int);
