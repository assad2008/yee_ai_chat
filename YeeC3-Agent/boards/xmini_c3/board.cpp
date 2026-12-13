#include "xmini.hpp"
#include "esp_efuse.h"
#include "esp_efuse_table.h"
#include "esp_flash.h"
#include "esp_log.h"

namespace xmini {
bool init(Board& board) {
    uint32_t capacity=0;
    if (esp_flash_get_physical_size(nullptr,&capacity)!=ESP_OK || capacity!=16u*1024*1024) {
        ESP_LOGE("board","Unexpected flash size, refusing Xmini initialization");
        return false;
    }
    gpio_config_t key{};
    key.pin_bit_mask=1ULL<<boot;
    key.mode=GPIO_MODE_INPUT;
    key.pull_up_en=GPIO_PULLUP_ENABLE;
    if (gpio_config(&key)!=ESP_OK) return false;

    i2c_master_bus_config_t bus{};
    bus.i2c_port=I2C_NUM_0;
    bus.sda_io_num=sda;
    bus.scl_io_num=scl;
    bus.clk_source=I2C_CLK_SRC_DEFAULT;
    bus.glitch_ignore_cnt=7;
    bus.flags.enable_internal_pullup=true;
    if (i2c_new_master_bus(&bus,&board.bus)!=ESP_OK) return false;
    board.codec_present=i2c_master_probe(board.bus,0x18,100)==ESP_OK;
    if (i2c_master_probe(board.bus,0x3c,100)==ESP_OK) {
        i2c_device_config_t oled{};
        oled.dev_addr_length=I2C_ADDR_BIT_LEN_7;
        oled.device_address=0x3c;
        oled.scl_speed_hz=400000;
        if (i2c_master_bus_add_device(board.bus,&oled,&board.oled)!=ESP_OK) return false;
    }
    // Never set eFuses. The original board must already have GPIO11 available.
    board.pa_allowed=board.codec_present && esp_efuse_read_field_bit(ESP_EFUSE_VDD_SPI_AS_GPIO);
    ESP_LOGI("board","OLED:%d ES8311:%d PA allowed:%d",
             !!board.oled,board.codec_present,board.pa_allowed);
    return board.oled || board.codec_present;
}
bool key_pressed() { return gpio_get_level(boot)==0; }
}  // namespace xmini
