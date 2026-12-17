#pragma once
#include "pcm.hpp"
#include "driver/i2c_master.h"
#include "driver/gpio.h"
#include "sdkconfig.h"
#include <cstdint>
#if !CONFIG_IDF_TARGET_ESP32C3
#error This board requires ESP32-C3
#endif
namespace xmini {
constexpr gpio_num_t sda=GPIO_NUM_3, scl=GPIO_NUM_4, boot=GPIO_NUM_9;
constexpr gpio_num_t mclk=GPIO_NUM_10, bclk=GPIO_NUM_8, lrck=GPIO_NUM_6;
constexpr gpio_num_t dout=GPIO_NUM_5, din=GPIO_NUM_7, pa=GPIO_NUM_11;
struct Board {
    i2c_master_bus_handle_t bus = nullptr;
    i2c_master_dev_handle_t oled = nullptr;
    bool codec_present = false;
    bool pa_allowed = false;
};
bool init(Board& board);
bool key_pressed();
bool codec_open(const Board& board, int volume);
// Change the output volume at runtime (0..80). When the codec is suspended the
// target is stored and applied on the next resume; when active the driver
// result is checked before saved_volume is updated.
bool codec_set_output(int raw);
// Suspend stops I2S channels and puts ES8311 into its low-power state while
// keeping the driver handles for a later resume.  resume() reapplies the
// saved volume and gain.
bool codec_resume();
bool codec_suspend();
bool capture(yee::Pcm& samples);
bool play(yee::Pcm& samples);
void speaker(bool on);
// Single WS2812 RGB LED on GPIO2 (startup strapping pin). Declared and driven
// only after led_open() succeeds; otherwise the board hides the led feature.
bool led_open();
bool led_ready();
bool led_set(uint8_t r,uint8_t g,uint8_t b);
void led_off();
// Configured build-time value (shown even before the codec opens).
float input_gain_db();
// Last value the ES8311 driver actually reported, or -1 when unavailable.
// A mismatch with input_gain_db() explains "it suddenly sounds quieter".
float input_gain_actual_db();
bool input_gain_ok();
// Battery voltage sense on GPIO2 / ADC1_CH2.  Initialization returns true
// only when a plausible pack is detected; otherwise GPIO2 remains free for
// the WS2812 LED.  battery_level() re-reads the ADC and reports a 0..100
// percentage (no charging state is exposed).
bool battery_init();
bool battery_ready();
bool battery_level(int& percent);
}  // namespace xmini
