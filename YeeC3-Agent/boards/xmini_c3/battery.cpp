#include "xmini.hpp"
#include "battery_curve.hpp"
#include "esp_adc/adc_oneshot.h"
#include "esp_log.h"
#include <atomic>
#include <mutex>

namespace xmini {
namespace {
// GPIO2 / ADC1_CH2 is also the WS2812 data pin on older boards.  Battery
// sensing takes ownership of the pin only when a plausible pack is present;
// otherwise the pin is released so the RGB LED keeps working.
constexpr adc_unit_t kBatteryUnit = ADC_UNIT_1;
constexpr adc_channel_t kBatteryChannel = ADC_CHANNEL_2;
constexpr int kSampleCount = 3;

adc_oneshot_unit_handle_t adc_handle = nullptr;
std::atomic<bool> battery_available{false};
std::mutex battery_mutex;

bool read_average_locked(int& average) {
    int sum = 0;
    int count = 0;
    int low = 4095;
    int high = 0;
    for (int i = 0; i < kSampleCount; ++i) {
        int raw = 0;
        if (adc_oneshot_read(adc_handle, kBatteryChannel, &raw) != ESP_OK) continue;
        if (raw < low) low = raw;
        if (raw > high) high = raw;
        sum += raw;
        ++count;
    }
    if (!count) return false;
    average = sum / count;
    // A divider is quiet over a few back-to-back reads.  A floating pin
    // tends to move further; require a reasonable spread before trusting it.
    return high - low <= 120;
}
}  // namespace

bool battery_init() {
    std::lock_guard<std::mutex> lock(battery_mutex);
    if (adc_handle) return battery_available.load();
    adc_oneshot_unit_init_cfg_t init{};
    init.unit_id = kBatteryUnit;
    init.ulp_mode = ADC_ULP_MODE_DISABLE;
    if (adc_oneshot_new_unit(&init, &adc_handle) != ESP_OK) {
        adc_handle = nullptr;
        ESP_LOGW("battery", "ADC unit unavailable; battery disabled");
        return false;
    }
    adc_oneshot_chan_cfg_t chan{};
    chan.atten = ADC_ATTEN_DB_12;
    chan.bitwidth = ADC_BITWIDTH_12;
    if (adc_oneshot_config_channel(adc_handle, kBatteryChannel, &chan) != ESP_OK) {
        adc_oneshot_del_unit(adc_handle);
        adc_handle = nullptr;
        ESP_LOGW("battery", "ADC channel unavailable; battery disabled");
        return false;
    }
    int average = 0;
    if (!read_average_locked(average) || !battery_raw_valid(average)) {
        ESP_LOGW("battery", "No plausible battery on ADC1_CH2 (average=%d); using GPIO2 for LED",
                 average);
        adc_oneshot_del_unit(adc_handle);
        adc_handle = nullptr;
        battery_available.store(false);
        return false;
    }
    battery_available.store(true);
    ESP_LOGI("battery", "ADC1_CH2 average=%d level=%d%%", average,
             battery_percent_from_raw(average));
    return true;
}

bool battery_ready() { return battery_available.load(); }

bool battery_level(int& percent) {
    std::lock_guard<std::mutex> lock(battery_mutex);
    if (!adc_handle || !battery_available.load()) return false;
    int average = 0;
    if (!read_average_locked(average) || !battery_raw_valid(average)) return false;
    percent = battery_percent_from_raw(average);
    return true;
}
}  // namespace xmini
