#pragma once
#include <cstddef>
#include <cstdint>
#include <string>

namespace yee {

enum class ControlAction : uint8_t {
    None = 0,
    SetVolume,
    AdjustVolume,
    SetMute,
    ResetAudio,
    GetStatus,
    SetBrightness,
    AdjustBrightness,
    SetScreen,
    SetDisplayPolicy,
    SetCaptions,
    SavePreferences,
    ShowPage,
    SetScene,
    SetLed,
};

enum class ControlSection : uint8_t { Audio = 0, Display, Network, System, Summary, Battery };
enum class ControlPage : uint8_t { None = 0, Clock, Device, Weather, Calendar };
enum class ControlScene : uint8_t { Normal = 0, Quiet, Night, Eco, Sleep, Study, Story };
enum class ControlScope : uint8_t { Preference = 0, Session, Scene, Boot };
enum class ControlLedMode : uint8_t { Off = 0, Solid, Breath, Rainbow, Status, Night };
enum class ControlLedColor : uint8_t {
    Warm = 0, Red, Orange, Yellow, Green, Cyan, Blue, Purple, Pink, White
};

constexpr uint32_t kControlFeatureLed = 1u << 0;
constexpr uint32_t kControlFeatureWeatherPage = 1u << 1;
constexpr uint32_t kControlFeatureCalendarPage = 1u << 2;
constexpr uint32_t kControlFeatureBattery = 1u << 3;

const char* control_action_name(ControlAction action);
const char* control_section_name(ControlSection section);
const char* control_page_name(ControlPage page);
const char* control_scene_name(ControlScene scene);
const char* control_scope_name(ControlScope scope);
const char* control_led_mode_name(ControlLedMode mode);
const char* control_led_color_name(ControlLedColor color);

// 固定的命令结构：解析结束后 cJSON 会被释放，队列只保存值副本。
struct ControlCommand {
    char request_id[49]{};
    char action_name[24]{};
    char error_code[24]{};
    uint32_t turn_id=0;
    uint32_t epoch=0;
    uint32_t received_ms=0;
    ControlAction action=ControlAction::None;
    bool valid=false;
    // 参数字段（按动作含义复用）
    int32_t value=0;
    int32_t value2=0;
    bool has_value=false;
    bool has_value2=false;
    bool flag=false;
    ControlSection section=ControlSection::Audio;
    ControlPage page=ControlPage::None;
    ControlScene scene=ControlScene::Normal;
    // Page payload (weather / calendar)
    char page_city[24]{};
    char page_text[40]{};
    char page_updated[12]{};
    char page_lunar[48]{};
    int32_t page_temp=0;
    bool has_page_temp=false;
    // LED parameters
    ControlLedMode led_mode=ControlLedMode::Off;
    bool has_led_mode=false;
    ControlLedColor led_color=ControlLedColor::Warm;
    bool has_led_color=false;
    int32_t led_brightness=0;
    bool has_led_brightness=false;
    int32_t led_delta=0;
    bool has_led_delta=false;
    bool persist=false;
    ControlScope scope=ControlScope::Boot;
    bool has_scope=false;
    bool has_if_revision=false;
    uint32_t if_revision=0;
    uint32_t ttl_ms=1200;
};

struct ControlPreferences {
    int32_t volume_raw=60;   // 0..80（0 仅在首次迁移时表示旧配置静音）
    int32_t brightness=50;   // 1..100，50 对应历史 0x80 对比度
    uint32_t dim_s=60;       // 0 或 5..3600
    uint32_t off_s=0;        // 0 或 10..7200
    uint8_t captions=1;      // 0/1
    uint32_t saved_revision=0;
};

struct ControlState {
    ControlPreferences prefs;
    ControlPreferences saved;
    uint32_t revision=1;
    bool muted=false;
    int32_t resume_raw=60;
    ControlScene scene=ControlScene::Normal;
    bool manual_off=false;
    bool dimmed=false;
    // 仅当前连接有效（重连/换人清除）
    // LED / WS2812 runtime state (not persisted daily preferences)
    ControlLedMode led_mode=ControlLedMode::Off;
    ControlLedColor led_color=ControlLedColor::Warm;
    int32_t led_brightness=50;
    bool session_volume=false;
    int32_t session_volume_pct=0;
    bool session_brightness=false;
    int32_t session_brightness_pct=0;
    int8_t session_captions=-1;
    // 场景内的临时调整
    bool scene_volume=false;
    int32_t scene_volume_pct=0;
    bool scene_brightness=false;
    int32_t scene_brightness_pct=0;
    // 待合并写入 NVS 的偏好
    bool dirty=false;
    bool save_failed=false;
    uint32_t dirty_since=0;
    uint32_t dirty_revision=0;
};

struct ControlOutcome {
    bool success=false;
    char code[24]="ok";
    ControlAction action=ControlAction::None;
    uint32_t revision=0;
    bool changed=false;
    // audio data
    bool has_audio=false;
    int32_t volume=0;
    int32_t percent=0;
    int32_t resume_percent=-1;
    bool muted=false;
    // display data
    bool has_screen=false;
    int32_t brightness=0;
    bool on=false;
    bool dimmed=false;
    bool has_policy=false;
    int32_t dim_s=0;
    int32_t off_s=0;
    bool has_enabled=false;
    bool enabled=false;
    // save/status extras
    bool has_section=false;
    ControlSection section=ControlSection::Audio;
    bool needs_save=false;
    ControlPage page=ControlPage::None;
    ControlScene scene=ControlScene::Normal;
    bool page_scheduled=false;
    bool scene_scheduled=false;
    bool has_led=false;
    bool led_on=false;
    ControlLedMode led_mode=ControlLedMode::Off;
    ControlLedColor led_color=ControlLedColor::Warm;
    int32_t led_brightness=0;
    int32_t rssi=0;
    bool has_rssi=false;
    uint32_t uptime_s=0;
    bool has_uptime=false;
    int32_t battery_percent=0;
    bool has_battery=false;
    char summary[120]{};
    char persistence[12]="none";
    uint32_t params_hash=0;
};

// Compact snapshot shared by the UI task, diagnostics and the web admin.
struct ControlStatus {
    bool ready=false;
    int32_t volume_raw=0;
    int32_t volume_percent=0;
    int32_t resume_percent=0;
    bool muted=false;
    int32_t brightness=50;
    bool manual_off=false;
    bool dimmed=false;
    uint32_t dim_s=60;
    uint32_t off_s=0;
    bool captions=true;
    ControlScene scene=ControlScene::Normal;
    uint32_t revision=0;
    bool dirty=false;
    bool save_failed=false;
};

struct ControlDedupEntry {
    bool valid=false;
    char request_id[49]{};
    uint32_t turn_id=0;
    uint8_t action=0;
    uint32_t params_hash=0;
    bool persist=false;
    uint32_t at_ms=0;
    ControlOutcome outcome{};
};
struct ControlDedupLog {
    ControlDedupEntry entries[8]{};
    uint32_t next=0;
};
enum class ControlDedupResult : uint8_t { None, Replay, Conflict };

// Parse one `agent.command` JSON object. Returns false only when the envelope
// is malformed (missing/invalid action or request id); valid business actions
// with bad params still return true with valid=false and error_code set.
bool parse_control_command(const void* root_json, uint32_t now, ControlCommand& out);
// Parse POST /api/control body: {"action":"...", "params":{...}, ...}.
bool parse_http_control_command(const char* body, size_t length, uint32_t now, ControlCommand& out);

void control_init(ControlState& state, const ControlPreferences* loaded, int legacy_volume_raw, uint32_t now);
ControlOutcome control_execute(ControlState& state, const ControlCommand& cmd, uint32_t now);
ControlOutcome control_failure(const ControlState& state, const ControlCommand& cmd, const char* code);
void control_commit_save(ControlState& state, ControlSection section, bool ok, uint32_t now);
bool control_should_commit(const ControlState& state, uint32_t now, uint32_t delay_ms=3000);
void control_reset_session(ControlState& state, uint32_t now);
void control_wake(ControlState& state, uint32_t now);

int control_percent_from_raw(int raw);
int control_raw_from_percent(int percent);
int control_effective_volume_percent(const ControlState& state);
int control_effective_volume_raw(const ControlState& state);
int control_effective_brightness(const ControlState& state);
uint32_t control_effective_dim_s(const ControlState& state);
uint32_t control_effective_off_s(const ControlState& state);
bool control_effective_captions(const ControlState& state);
bool control_screen_should_be_on(const ControlState& state, bool session_active);
bool control_audio_gate_open(const ControlState& state);
bool control_scene_is_quiet(const ControlState& state, ControlScene scene);
struct ControlLedRgb { uint8_t r=0, g=0, b=0; };
bool control_led_scene_blocked(const ControlState& state);
ControlLedRgb control_led_output(const ControlState& state, uint32_t now_ms, int phase_code);

ControlDedupResult control_dedup_lookup(const ControlDedupLog& log, const ControlCommand& cmd, uint32_t now, ControlOutcome& out);
void control_dedup_record(ControlDedupLog& log, const ControlCommand& cmd, const ControlOutcome& outcome, uint32_t now);
void control_dedup_clear(ControlDedupLog& log);

std::string control_format_result(const ControlCommand& cmd, const ControlOutcome& outcome, uint32_t elapsed_ms);
std::string control_format_hello(const ControlState& state, uint32_t extra_features=0,
                                 const char* firmware_version=nullptr);
bool control_json_fits(const std::string& json, size_t limit=768);

} // namespace yee
