#include "xmini.hpp"
#include "driver/gpio.h"
#include "driver/rmt_tx.h"
#include "driver/rmt_encoder.h"
#include "esp_rom_sys.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include <mutex>

namespace xmini {
namespace {
constexpr gpio_num_t led_pin=GPIO_NUM_2;
rmt_channel_handle_t led_channel=nullptr;
rmt_encoder_handle_t led_encoder=nullptr;
bool led_initialized=false;
std::mutex led_mutex;

bool ensure_open() {
    if (led_initialized) return true;
    // Keep the strapping pin low before handing it to RMT.
    gpio_config_t boot{};
    boot.pin_bit_mask=1ULL<<led_pin;
    boot.mode=GPIO_MODE_OUTPUT;
    boot.pull_up_en=GPIO_PULLUP_DISABLE;
    boot.pull_down_en=GPIO_PULLDOWN_DISABLE;
    if (gpio_config(&boot)!=ESP_OK) return false;
    gpio_set_level(led_pin,0);

    rmt_tx_channel_config_t cfg{};
    cfg.gpio_num=led_pin;
    cfg.clk_src=RMT_CLK_SRC_DEFAULT;
    cfg.resolution_hz=10*1000*1000; // 0.1 us per tick
    cfg.mem_block_symbols=48;
    cfg.trans_queue_depth=2;
    if (rmt_new_tx_channel(&cfg,&led_channel)!=ESP_OK) {
        led_channel=nullptr;
        return false;
    }
    rmt_bytes_encoder_config_t enc{};
    // WS2812 at 10 MHz: 0 = 0.3 us high + 0.9 us low, 1 = 0.8 us + 0.4 us.
    enc.bit0.level0=1; enc.bit0.duration0=3;
    enc.bit0.level1=0; enc.bit0.duration1=9;
    enc.bit1.level0=1; enc.bit1.duration0=8;
    enc.bit1.level1=0; enc.bit1.duration1=4;
    enc.flags.msb_first=1;
    if (rmt_new_bytes_encoder(&enc,&led_encoder)!=ESP_OK) {
        rmt_del_channel(led_channel);
        led_channel=nullptr;
        return false;
    }
    if (rmt_enable(led_channel)!=ESP_OK) {
        rmt_del_encoder(led_encoder);
        rmt_del_channel(led_channel);
        led_channel=nullptr; led_encoder=nullptr;
        return false;
    }
    // Ensure a >50 us low reset boundary before the first frame.
    esp_rom_delay_us(100);
    led_initialized=true;
    return true;
}
bool write_rgb(uint8_t r,uint8_t g,uint8_t b) {
    std::lock_guard<std::mutex> lock(led_mutex);
    if (!ensure_open() || !led_channel || !led_encoder) return false;
    const uint8_t data[3]={g,r,b}; // WS2812 expects GRB order
    rmt_transmit_config_t tx{};
    tx.loop_count=0;
    if (rmt_transmit(led_channel,led_encoder,data,sizeof(data),&tx)!=ESP_OK) return false;
    if (rmt_tx_wait_all_done(led_channel,pdMS_TO_TICKS(50))!=ESP_OK) return false;
    // >50 us low latches the frame and resets the pulse chain.
    esp_rom_delay_us(80);
    return true;
}
} // namespace

bool led_open() {
    if (!ensure_open()) return false;
    write_rgb(0,0,0);
    return true;
}
bool led_ready() {
    return led_initialized && led_channel && led_encoder;
}
bool led_set(uint8_t r,uint8_t g,uint8_t b) {
    return write_rgb(r,g,b);
}
void led_off() {
    write_rgb(0,0,0);
}
} // namespace xmini
