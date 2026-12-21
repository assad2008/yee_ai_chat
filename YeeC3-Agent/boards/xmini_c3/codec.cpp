#include "xmini.hpp"
#include "driver/i2s_std.h"
#include "esp_codec_dev.h"
#include "esp_codec_dev_defaults.h"
#include <mutex>

namespace xmini {
#ifndef YEE_INPUT_GAIN_DB
#define YEE_INPUT_GAIN_DB 30
#endif
static esp_codec_dev_handle_t dev=nullptr;
static i2s_chan_handle_t tx=nullptr,rx=nullptr;
static int saved_volume=60;
static bool initialized=false,enabled=false,pa_ready=false,pa_on=false;
static float applied_gain=-1.0f;
static bool gain_ok=false;

static std::recursive_mutex codec_mutex;
static bool codec_format(esp_codec_dev_sample_info_t& fmt) {
    fmt.bits_per_sample=16;
    fmt.channel=1;
    fmt.sample_rate=yee::kRate;
    return true;
}

bool codec_resume() {
    std::lock_guard<std::recursive_mutex> lock(codec_mutex);
    if (!initialized || !dev) return false;
    if (enabled) return true;
    esp_codec_dev_sample_info_t fmt{};
    codec_format(fmt);
    if (esp_codec_dev_open(dev,&fmt)!=ESP_CODEC_DEV_OK) return false;
    if (esp_codec_dev_set_out_vol(dev,saved_volume)!=ESP_CODEC_DEV_OK ||
        esp_codec_dev_set_in_gain(dev,float(YEE_INPUT_GAIN_DB))!=ESP_CODEC_DEV_OK) {
        esp_codec_dev_close(dev);
        return false;
    }
    // The codec-layer wrapper does not return the ES8311 set_mic_gain result;
    // read it back so a silent gain mismatch is visible on the status page
    // instead of only sounding quieter after a resume.
    float actual=-1.0f;
    if (esp_codec_dev_get_in_gain(dev,&actual)==ESP_CODEC_DEV_OK) {
        applied_gain=actual;
        const float delta=actual-float(YEE_INPUT_GAIN_DB);
        gain_ok=delta>-1.0f && delta<1.0f;
    } else {
        applied_gain=-1.0f;
        gain_ok=false;
    }
    enabled=true;
    return true;
}

bool codec_suspend() {
    std::lock_guard<std::recursive_mutex> lock(codec_mutex);
    if (!initialized || !dev || !enabled) return true;
    speaker(false);
    if (esp_codec_dev_close(dev)!=ESP_CODEC_DEV_OK) return false;
    enabled=false;
    return true;
}

bool codec_open(const Board& board, int volume) {
    std::lock_guard<std::recursive_mutex> lock(codec_mutex);
    if (!board.codec_present || !board.pa_allowed || volume<0 || volume>80) return false;
    if (gpio_set_level(pa,0)!=ESP_OK || gpio_set_direction(pa,GPIO_MODE_OUTPUT)!=ESP_OK) return false;
    pa_ready=true;
    pa_on=false;
    if (initialized) {
        saved_volume=volume;
        if (enabled) return esp_codec_dev_set_out_vol(dev,volume)==ESP_CODEC_DEV_OK;
        return codec_resume();
    }

    i2s_chan_config_t chan=I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0,I2S_ROLE_MASTER);
    chan.dma_desc_num=6;
    chan.dma_frame_num=160;
    chan.auto_clear=true;
    if (i2s_new_channel(&chan,&tx,&rx)!=ESP_OK) return false;
    i2s_std_config_t cfg{};
    cfg.clk_cfg=I2S_STD_CLK_DEFAULT_CONFIG(16000);
    cfg.slot_cfg=I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT,I2S_SLOT_MODE_STEREO);
    cfg.gpio_cfg.mclk=mclk;
    cfg.gpio_cfg.bclk=bclk;
    cfg.gpio_cfg.ws=lrck;
    cfg.gpio_cfg.dout=dout;
    cfg.gpio_cfg.din=din;
    if (i2s_channel_init_std_mode(tx,&cfg)!=ESP_OK ||
        i2s_channel_init_std_mode(rx,&cfg)!=ESP_OK) {
        if (tx) i2s_del_channel(tx);
        if (rx) i2s_del_channel(rx);
        tx=rx=nullptr;
        return false;
    }
    if (i2s_channel_enable(tx)!=ESP_OK || i2s_channel_enable(rx)!=ESP_OK) {
        i2s_del_channel(tx);
        i2s_del_channel(rx);
        tx=rx=nullptr;
        return false;
    }

    audio_codec_i2s_cfg_t data_cfg{};
    data_cfg.port=I2S_NUM_0;
    data_cfg.rx_handle=rx;
    data_cfg.tx_handle=tx;
    audio_codec_i2c_cfg_t ctl_cfg{};
    ctl_cfg.port=I2C_NUM_0;
    ctl_cfg.addr=ES8311_CODEC_DEFAULT_ADDR;
    ctl_cfg.bus_handle=board.bus;
    es8311_codec_cfg_t es{};
    es.ctrl_if=audio_codec_new_i2c_ctrl(&ctl_cfg);
    es.gpio_if=audio_codec_new_gpio();
    if (!es.ctrl_if || !es.gpio_if) return false;
    es.codec_mode=ESP_CODEC_DEV_WORK_MODE_BOTH;
    es.pa_pin=-1; // PA is controlled only by speaker(), never by codec startup.
    es.use_mclk=true;
    es.hw_gain.pa_voltage=5.0f;
    es.hw_gain.codec_dac_voltage=3.3f;
    esp_codec_dev_cfg_t device{};
    device.dev_type=ESP_CODEC_DEV_TYPE_IN_OUT;
    device.codec_if=es8311_codec_new(&es);
    device.data_if=audio_codec_new_i2s_data(&data_cfg);
    if (!device.codec_if || !device.data_if) return false;
    dev=esp_codec_dev_new(&device);
    if (!dev) return false;
    initialized=true;
    saved_volume=volume;
    if (!codec_resume()) {
        esp_codec_dev_delete(dev);
        dev=nullptr;
        initialized=false;
        return false;
    }
    return true;
}

bool codec_set_output(int raw) {
    std::lock_guard<std::recursive_mutex> lock(codec_mutex);
    if (!initialized || !dev || raw<0 || raw>80) return false;
    if (!enabled) {
        saved_volume=raw;
        return true;
    }
    if (esp_codec_dev_set_out_vol(dev,raw)!=ESP_CODEC_DEV_OK) return false;
    saved_volume=raw;
    return true;
}
bool capture(yee::Pcm& samples) {
    std::lock_guard<std::recursive_mutex> lock(codec_mutex);
    return enabled && esp_codec_dev_read(dev,samples.data(),sizeof(samples))==ESP_CODEC_DEV_OK;
}
bool play(yee::Pcm& samples) {
    std::lock_guard<std::recursive_mutex> lock(codec_mutex);
    return enabled && esp_codec_dev_write(dev,samples.data(),sizeof(samples))==ESP_CODEC_DEV_OK;
}
void speaker(bool on) {
    std::lock_guard<std::recursive_mutex> lock(codec_mutex);
    // A suspended codec is still a valid reason to force the external PA low.
    if (!pa_ready) return;
    const bool target=on && enabled;
    if (target!=pa_on) {
        if (gpio_set_level(pa,target?1:0)==ESP_OK)
            pa_on=target;
    }
}
float input_gain_db() { return float(YEE_INPUT_GAIN_DB); }
float input_gain_actual_db() { return applied_gain; }
bool input_gain_ok() { return gain_ok; }
}  // namespace xmini
