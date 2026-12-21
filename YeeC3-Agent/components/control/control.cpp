#include "control.hpp"
#include "cJSON.h"
#include <algorithm>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <memory>
#include <string>

namespace yee {
namespace {

constexpr uint32_t kDedupTtlMs=30000;
constexpr uint32_t kDimMin=5, kDimMax=3600, kOffMin=10, kOffMax=7200;

int clamp_int(int v,int lo,int hi) {
    return v<lo?lo:(v>hi?hi:v);
}

bool is_int_item(const cJSON* item,int32_t& out) {
    if (!cJSON_IsNumber(item)) return false;
    const double d=item->valuedouble;
    if (!std::isfinite(d) || d!=std::trunc(d) || d<-2147483648.0 || d>2147483647.0)
        return false;
    out=int32_t(d);
    return true;
}

bool is_uint_item(const cJSON* item,uint32_t& out) {
    if (!cJSON_IsNumber(item)) return false;
    const double d=item->valuedouble;
    if (!std::isfinite(d) || d!=std::trunc(d) || d<0 || d>4294967295.0)
        return false;
    out=uint32_t(d);
    return true;
}

bool has_only(const cJSON* obj,std::initializer_list<const char*> allowed) {
    if (!cJSON_IsObject(obj)) return false;
    for (const cJSON* item=obj->child;item;item=item->next) {
        bool ok=false;
        for (const char* name:allowed)
            if (!std::strcmp(item->string,name)) { ok=true; break; }
        if (!ok) return false;
    }
    return true;
}

bool copy_text(const cJSON* item,char* out,size_t cap) {
    if (!item) return true;
    if (!cJSON_IsString(item) || !item->valuestring) return false;
    const size_t n=std::strlen(item->valuestring);
    if (n>=cap) return false;
    std::memcpy(out,item->valuestring,n+1);
    return true;
}

bool led_mode_from_string(const char* s,ControlLedMode& mode) {
    if (!s) return false;
    if (!std::strcmp(s,"off")) mode=ControlLedMode::Off;
    else if (!std::strcmp(s,"solid")) mode=ControlLedMode::Solid;
    else if (!std::strcmp(s,"breath")) mode=ControlLedMode::Breath;
    else if (!std::strcmp(s,"rainbow")) mode=ControlLedMode::Rainbow;
    else if (!std::strcmp(s,"status")) mode=ControlLedMode::Status;
    else if (!std::strcmp(s,"night")) mode=ControlLedMode::Night;
    else return false;
    return true;
}

bool led_color_from_string(const char* s,ControlLedColor& color) {
    if (!s) return false;
    if (!std::strcmp(s,"warm")) color=ControlLedColor::Warm;
    else if (!std::strcmp(s,"red")) color=ControlLedColor::Red;
    else if (!std::strcmp(s,"orange")) color=ControlLedColor::Orange;
    else if (!std::strcmp(s,"yellow")) color=ControlLedColor::Yellow;
    else if (!std::strcmp(s,"green")) color=ControlLedColor::Green;
    else if (!std::strcmp(s,"cyan")) color=ControlLedColor::Cyan;
    else if (!std::strcmp(s,"blue")) color=ControlLedColor::Blue;
    else if (!std::strcmp(s,"purple")) color=ControlLedColor::Purple;
    else if (!std::strcmp(s,"pink")) color=ControlLedColor::Pink;
    else if (!std::strcmp(s,"white")) color=ControlLedColor::White;
    else return false;
    return true;
}

bool no_duplicate_keys(const cJSON* obj) {
    if (!cJSON_IsObject(obj)) return true;
    for (const cJSON* item=obj->child;item;item=item->next) {
        if (!item->string) return false;
        for (const cJSON* prev=obj->child;prev!=item;prev=prev->next) {
            if (prev->string && !std::strcmp(prev->string,item->string)) return false;
        }
    }
    return true;
}

bool valid_request_id(const char* s) {
    if (!s) return false;
    const size_t n=std::strlen(s);
    if (n<1 || n>48) return false;
    for (size_t i=0;i<n;++i) {
        const unsigned char c=static_cast<unsigned char>(s[i]);
        const bool ok=(c>='a'&&c<='z')||(c>='A'&&c<='Z')||(c>='0'&&c<='9')||c=='_'||c=='-';
        if (!ok) return false;
    }
    return true;
}

void set_code(ControlOutcome& out,const char* code) {
    std::snprintf(out.code,sizeof(out.code),"%s",code?code:"ok");
}
void set_persistence(ControlOutcome& out,const char* value) {
    std::snprintf(out.persistence,sizeof(out.persistence),"%s",value?value:"none");
}
void set_invalid(ControlCommand& out,const char* code) {
    out.valid=false;
    std::snprintf(out.error_code,sizeof(out.error_code),"%s",code?code:"invalid_params");
}

const char* section_from_string(const char* s) {
    if (!s) return nullptr;
    if (!std::strcmp(s,"audio")) return "audio";
    if (!std::strcmp(s,"display")) return "display";
    if (!std::strcmp(s,"network")) return "network";
    if (!std::strcmp(s,"system")) return "system";
    if (!std::strcmp(s,"summary")) return "summary";
    if (!std::strcmp(s,"battery")) return "battery";
    return nullptr;
}

bool parse_action(const char* name,ControlAction& action) {
    struct Entry { const char* name; ControlAction action; };
    static constexpr Entry table[]={
        {"set_volume",ControlAction::SetVolume},
        {"adjust_volume",ControlAction::AdjustVolume},
        {"set_mute",ControlAction::SetMute},
        {"reset_audio",ControlAction::ResetAudio},
        {"get_status",ControlAction::GetStatus},
        {"set_brightness",ControlAction::SetBrightness},
        {"adjust_brightness",ControlAction::AdjustBrightness},
        {"set_screen",ControlAction::SetScreen},
        {"set_display_policy",ControlAction::SetDisplayPolicy},
        {"set_captions",ControlAction::SetCaptions},
        {"save_preferences",ControlAction::SavePreferences},
        {"show_page",ControlAction::ShowPage},
        {"set_scene",ControlAction::SetScene},
        {"set_led",ControlAction::SetLed},
    };
    for (const auto& e:table) {
        if (!std::strcmp(name,e.name)) { action=e.action; return true; }
    }
    return false;
}

bool valid_pref_values(const ControlPreferences& p) {
    if (p.volume_raw<0 || p.volume_raw>80) return false;
    if (p.brightness<1 || p.brightness>100) return false;
    if (!(p.dim_s==0 || (p.dim_s>=kDimMin && p.dim_s<=kDimMax))) return false;
    if (!(p.off_s==0 || (p.off_s>=kOffMin && p.off_s<=kOffMax))) return false;
    if (p.dim_s && p.off_s && p.dim_s>=p.off_s) return false;
    if (p.captions>1) return false;
    return true;
}

bool parse_core(const cJSON* root,bool require_request_id,uint32_t now,ControlCommand& out) {
    out=ControlCommand{};
    out.received_ms=now;
    if (!cJSON_IsObject(root)) return false;
    const cJSON* action_item=cJSON_GetObjectItemCaseSensitive(root,"action");
    if (!cJSON_IsString(action_item) || !action_item->valuestring || !action_item->valuestring[0])
        return false;
    const char* action_name=action_item->valuestring;
    if (std::strlen(action_name)>=sizeof(out.action_name)) return false;
    std::snprintf(out.action_name,sizeof(out.action_name),"%s",action_name);

    if (require_request_id) {
        const cJSON* rid=cJSON_GetObjectItemCaseSensitive(root,"request_id");
        if (!cJSON_IsString(rid) || !valid_request_id(rid->valuestring)) return false;
        std::snprintf(out.request_id,sizeof(out.request_id),"%s",rid->valuestring);
        const cJSON* tid=cJSON_GetObjectItemCaseSensitive(root,"turn_id");
        if (tid && !is_uint_item(tid,out.turn_id)) return false;
        if (!tid) out.turn_id=0;
    } else {
        std::snprintf(out.request_id,sizeof(out.request_id),"web");
        out.turn_id=0;
    }

    out.valid=true;
    if (!parse_action(action_name,out.action)) {
        set_invalid(out,"unsupported");
        return true;
    }

    const cJSON* persist_item=cJSON_GetObjectItemCaseSensitive(root,"persist");
    if (persist_item) {
        if (!cJSON_IsBool(persist_item)) { set_invalid(out,"invalid_params"); return true; }
        out.persist=cJSON_IsTrue(persist_item);
    }
    const cJSON* scope_item=cJSON_GetObjectItemCaseSensitive(root,"scope");
    if (scope_item) {
        if (!cJSON_IsString(scope_item) || !scope_item->valuestring) {
            set_invalid(out,"invalid_params"); return true;
        }
        const char* s=scope_item->valuestring;
        if (!std::strcmp(s,"preference")) out.scope=ControlScope::Preference;
        else if (!std::strcmp(s,"session")) out.scope=ControlScope::Session;
        else if (!std::strcmp(s,"scene")) out.scope=ControlScope::Scene;
        else if (!std::strcmp(s,"boot")) out.scope=ControlScope::Boot;
        else { set_invalid(out,"invalid_params"); return true; }
        out.has_scope=true;
    } else {
        out.scope=out.persist?ControlScope::Preference:ControlScope::Boot;
    }
    if ((out.scope==ControlScope::Preference && !out.persist) ||
        (out.scope!=ControlScope::Preference && out.persist)) {
        set_invalid(out,"invalid_params"); return true;
    }

    const cJSON* rev_item=cJSON_GetObjectItemCaseSensitive(root,"if_revision");
    if (rev_item) {
        uint32_t value=0;
        if (!is_uint_item(rev_item,value)) { set_invalid(out,"invalid_params"); return true; }
        out.has_if_revision=true;
        out.if_revision=value;
    }
    const cJSON* ttl_item=cJSON_GetObjectItemCaseSensitive(root,"ttl_ms");
    if (ttl_item) {
        int32_t value=0;
        if (!is_int_item(ttl_item,value) || value<100 || value>5000) {
            set_invalid(out,"invalid_params"); return true;
        }
        out.ttl_ms=uint32_t(value);
    }

    const cJSON* params=cJSON_GetObjectItemCaseSensitive(root,"params");
    if (params && (!cJSON_IsObject(params) || !no_duplicate_keys(params))) {
        set_invalid(out,"invalid_params"); return true;
    }
    auto param=[](const cJSON* obj,const char* key) -> const cJSON* {
        return obj?cJSON_GetObjectItemCaseSensitive(obj,key):nullptr;
    };

    switch (out.action) {
        case ControlAction::SetVolume:
        case ControlAction::SetBrightness: {
            if (!has_only(params,{"percent"})) { set_invalid(out,"invalid_params"); return true; }
            int32_t value=0;
            if (!is_int_item(param(params,"percent"),value) || value<1 || value>100) {
                set_invalid(out,"invalid_params"); return true;
            }
            out.value=value; out.has_value=true;
            break;
        }
        case ControlAction::AdjustVolume:
        case ControlAction::AdjustBrightness: {
            if (!has_only(params,{"delta"})) { set_invalid(out,"invalid_params"); return true; }
            int32_t value=0;
            if (!is_int_item(param(params,"delta"),value) || value==0 || value<-100 || value>100) {
                set_invalid(out,"invalid_params"); return true;
            }
            out.value=value; out.has_value=true;
            break;
        }
        case ControlAction::SetMute:
        case ControlAction::SetScreen:
        case ControlAction::SetCaptions: {
            const char* key=out.action==ControlAction::SetMute?"enabled":
                out.action==ControlAction::SetScreen?"on":"enabled";
            if (!has_only(params,{key})) { set_invalid(out,"invalid_params"); return true; }
            const cJSON* item=param(params,key);
            if (!cJSON_IsBool(item)) { set_invalid(out,"invalid_params"); return true; }
            out.flag=cJSON_IsTrue(item);
            break;
        }
        case ControlAction::ResetAudio: {
            if (params && !has_only(params,{})) { set_invalid(out,"invalid_params"); return true; }
            break;
        }
        case ControlAction::GetStatus: {
            if (!has_only(params,{"section"})) { set_invalid(out,"invalid_params"); return true; }
            const cJSON* item=param(params,"section");
            const char* s=cJSON_IsString(item)?section_from_string(item->valuestring):nullptr;
            if (!s) { set_invalid(out,"invalid_params"); return true; }
            if (!std::strcmp(s,"audio")) out.section=ControlSection::Audio;
            else if (!std::strcmp(s,"display")) out.section=ControlSection::Display;
            else if (!std::strcmp(s,"network")) out.section=ControlSection::Network;
            else if (!std::strcmp(s,"system")) out.section=ControlSection::System;
            else if (!std::strcmp(s,"battery")) out.section=ControlSection::Battery;
            else out.section=ControlSection::Summary;
            break;
        }
        case ControlAction::SetDisplayPolicy: {
            if (!params || !has_only(params,{"dim_s","off_s"})) {
                set_invalid(out,"invalid_params"); return true;
            }
            const cJSON* dim=param(params,"dim_s");
            const cJSON* off=param(params,"off_s");
            if (!dim && !off) { set_invalid(out,"invalid_params"); return true; }
            if (dim) {
                int32_t value=0;
                if (!is_int_item(dim,value) || !(value==0 || (value>=int32_t(kDimMin) && value<=int32_t(kDimMax)))) {
                    set_invalid(out,"invalid_params"); return true;
                }
                out.value=value; out.has_value=true;
            }
            if (off) {
                int32_t value=0;
                if (!is_int_item(off,value) || !(value==0 || (value>=int32_t(kOffMin) && value<=int32_t(kOffMax)))) {
                    set_invalid(out,"invalid_params"); return true;
                }
                out.value2=value; out.has_value2=true;
            }
            break;
        }
        case ControlAction::SavePreferences: {
            if (!has_only(params,{"section"})) { set_invalid(out,"invalid_params"); return true; }
            const cJSON* item=param(params,"section");
            if (!cJSON_IsString(item) || !item->valuestring ||
                (std::strcmp(item->valuestring,"audio") && std::strcmp(item->valuestring,"display"))) {
                set_invalid(out,"invalid_params"); return true;
            }
            out.section=!std::strcmp(item->valuestring,"audio")?ControlSection::Audio:ControlSection::Display;
            if (!out.has_if_revision) { set_invalid(out,"invalid_params"); return true; }
            break;
        }
        case ControlAction::ShowPage: {
            const cJSON* item=param(params,"page");
            if (!cJSON_IsString(item) || !item->valuestring) {
                set_invalid(out,"invalid_params"); return true;
            }
            if (!std::strcmp(item->valuestring,"clock") || !std::strcmp(item->valuestring,"device")) {
                if (!has_only(params,{"page"})) { set_invalid(out,"invalid_params"); return true; }
                out.page=!std::strcmp(item->valuestring,"clock")?ControlPage::Clock:ControlPage::Device;
            } else if (!std::strcmp(item->valuestring,"weather")) {
                if (!has_only(params,{"page","city","temp","text","updated"})) {
                    set_invalid(out,"invalid_params"); return true;
                }
                out.page=ControlPage::Weather;
                if (!copy_text(param(params,"city"),out.page_city,sizeof(out.page_city)) ||
                    !copy_text(param(params,"text"),out.page_text,sizeof(out.page_text)) ||
                    !copy_text(param(params,"updated"),out.page_updated,sizeof(out.page_updated))) {
                    set_invalid(out,"invalid_params"); return true;
                }
                const cJSON* temp=param(params,"temp");
                if (temp) {
                    int32_t value=0;
                    if (!is_int_item(temp,value) || value<-50 || value>60) {
                        set_invalid(out,"invalid_params"); return true;
                    }
                    out.page_temp=value;
                    out.has_page_temp=true;
                }
            } else if (!std::strcmp(item->valuestring,"calendar")) {
                if (!has_only(params,{"page","lunar"})) {
                    set_invalid(out,"invalid_params"); return true;
                }
                out.page=ControlPage::Calendar;
                if (!copy_text(param(params,"lunar"),out.page_lunar,sizeof(out.page_lunar))) {
                    set_invalid(out,"invalid_params"); return true;
                }
            } else { set_invalid(out,"invalid_params"); return true; }
            break;
        }
        case ControlAction::SetScene: {
            if (!has_only(params,{"name"})) { set_invalid(out,"invalid_params"); return true; }
            const cJSON* item=param(params,"name");
            if (!cJSON_IsString(item) || !item->valuestring) {
                set_invalid(out,"invalid_params"); return true;
            }
            if (!std::strcmp(item->valuestring,"normal")) out.scene=ControlScene::Normal;
            else if (!std::strcmp(item->valuestring,"quiet")) out.scene=ControlScene::Quiet;
            else if (!std::strcmp(item->valuestring,"night")) out.scene=ControlScene::Night;
            else if (!std::strcmp(item->valuestring,"eco")) out.scene=ControlScene::Eco;
            else if (!std::strcmp(item->valuestring,"sleep")) out.scene=ControlScene::Sleep;
            else if (!std::strcmp(item->valuestring,"study")) out.scene=ControlScene::Study;
            else if (!std::strcmp(item->valuestring,"story")) out.scene=ControlScene::Story;
            else { set_invalid(out,"invalid_params"); return true; }
            break;
        }
        case ControlAction::SetLed: {
            if (!params || !has_only(params,{"mode","color","brightness","delta"})) {
                set_invalid(out,"invalid_params"); return true;
            }
            const cJSON* mode=param(params,"mode");
            const cJSON* color=param(params,"color");
            const cJSON* brightness=param(params,"brightness");
            const cJSON* delta=param(params,"delta");
            if (!mode && !color && !brightness && !delta) {
                set_invalid(out,"invalid_params"); return true;
            }
            if (brightness && delta) { set_invalid(out,"invalid_params"); return true; }
            if (mode) {
                if (!cJSON_IsString(mode) || !led_mode_from_string(mode->valuestring,out.led_mode)) {
                    set_invalid(out,"invalid_params"); return true;
                }
                out.has_led_mode=true;
            }
            if (color) {
                if (!cJSON_IsString(color) || !led_color_from_string(color->valuestring,out.led_color)) {
                    set_invalid(out,"invalid_params"); return true;
                }
                out.has_led_color=true;
            }
            if (brightness) {
                int32_t value=0;
                if (!is_int_item(brightness,value) || value<1 || value>100) {
                    set_invalid(out,"invalid_params"); return true;
                }
                out.led_brightness=value; out.has_led_brightness=true;
            }
            if (delta) {
                int32_t value=0;
                if (!is_int_item(delta,value) || value==0 || value<-100 || value>100) {
                    set_invalid(out,"invalid_params"); return true;
                }
                out.led_delta=value; out.has_led_delta=true;
            }
            break;
        }
        case ControlAction::None:
            set_invalid(out,"unsupported");
            break;
    }
    return true;
}

int scene_volume_cap(ControlScene scene) {
    if (scene==ControlScene::Quiet) return 30;
    if (scene==ControlScene::Night) return 25;
    if (scene==ControlScene::Study) return 40;
    if (scene==ControlScene::Story) return 35;
    return 0;
}
int scene_brightness_cap(ControlScene scene) {
    if (scene==ControlScene::Quiet) return 35;
    if (scene==ControlScene::Night) return 20;
    if (scene==ControlScene::Story) return 20;
    return 0;
}

void mark_boot_change(ControlState& state) {
    ++state.revision;
    if (state.revision==0) state.revision=1;
}
void mark_pref_change(ControlState& state,uint32_t now) {
    mark_boot_change(state);
    state.dirty=true;
    state.save_failed=false;
    state.dirty_since=now;
    state.dirty_revision=state.revision;
}
const char* persistence_for(const ControlState& state,ControlScope scope,bool persist) {
    if (scope!=ControlScope::Preference || !persist) return "none";
    return state.dirty?"pending":"saved";
}

void fill_audio(const ControlState& state,ControlOutcome& out) {
    out.has_audio=true;
    out.muted=state.muted;
    const int pct=control_effective_volume_percent(state);
    const int raw=control_effective_volume_raw(state);
    out.volume=state.muted?0:raw;
    out.percent=state.muted?0:pct;
    if (state.resume_raw>0) out.resume_percent=control_percent_from_raw(state.resume_raw);
    else out.resume_percent=pct>0?pct:75;
    out.revision=state.revision;
}

void fill_display(const ControlState& state,ControlOutcome& out) {
    out.has_screen=true;
    out.brightness=control_effective_brightness(state);
    out.on=!state.manual_off;
    out.dimmed=state.dimmed;
    out.has_policy=true;
    out.dim_s=int32_t(control_effective_dim_s(state));
    out.off_s=int32_t(control_effective_off_s(state));
    out.revision=state.revision;
}

uint32_t command_hash(const ControlCommand& cmd) {
    uint32_t h=2166136261u;
    auto mix=[&](uint32_t v) { h^=v; h*=16777619u; };
    mix(uint32_t(cmd.action));
    mix(uint32_t(cmd.value));
    mix(uint32_t(cmd.value2));
    mix(uint8_t(cmd.flag) | (uint8_t(cmd.has_value)<<8) | (uint8_t(cmd.has_value2)<<16));
    mix(uint32_t(cmd.section) | (uint32_t(cmd.page)<<8) | (uint32_t(cmd.scene)<<16));
    mix(uint32_t(cmd.persist) | (uint32_t(cmd.scope)<<8) | (uint32_t(cmd.has_if_revision)<<16));
    mix(cmd.if_revision);
    auto mix_bytes=[&](const char* text) {
        for (const unsigned char* p=reinterpret_cast<const unsigned char*>(text);p && *p;++p)
            mix(*p);
        mix(0x9e3779b9u);
    };
    mix_bytes(cmd.page_city);
    mix_bytes(cmd.page_text);
    mix_bytes(cmd.page_updated);
    mix_bytes(cmd.page_lunar);
    mix(uint32_t(cmd.page_temp) | (uint32_t(cmd.has_page_temp)<<8));
    mix(uint32_t(cmd.led_mode) | (uint32_t(cmd.has_led_mode)<<8) |
        (uint32_t(cmd.led_color)<<16) | (uint32_t(cmd.has_led_color)<<24));
    mix(uint32_t(cmd.led_brightness) | (uint32_t(cmd.has_led_brightness)<<8));
    mix(uint32_t(cmd.led_delta) | (uint32_t(cmd.has_led_delta)<<8));
    return h;
}

std::string escape_json(const char* text) {
    std::string out;
    for (const unsigned char* p=reinterpret_cast<const unsigned char*>(text?text:"");*p;++p) {
        const unsigned char c=*p;
        if (c=='"' || c=='\\') { out.push_back('\\'); out.push_back(char(c)); }
        else if (c=='\n') out+="\\n";
        else if (c=='\r') out+="\\r";
        else if (c=='\t') out+="\\t";
        else if (c<0x20) { char tmp[8]; std::snprintf(tmp,sizeof(tmp),"\\u%04x",unsigned(c)); out+=tmp; }
        else out.push_back(char(c));
    }
    return out;
}

void append_audio_data(const ControlOutcome& out,std::string& data) {
    char buf[160];
    std::snprintf(buf,sizeof(buf),
        R"("volume":%d,"percent":%d,"muted":%s)",
        int(out.volume),int(out.percent),out.muted?"true":"false");
    data+=buf;
    if (out.resume_percent>=0) {
        std::snprintf(buf,sizeof(buf),R"(,"resume_percent":%d)",int(out.resume_percent));
        data+=buf;
    }
}

void append_screen_data(const ControlOutcome& out,std::string& data) {
    char buf[160];
    std::snprintf(buf,sizeof(buf),
        R"("brightness":%d,"on":%s,"dimmed":%s)",
        int(out.brightness),out.on?"true":"false",out.dimmed?"true":"false");
    data+=buf;
}

void append_policy_data(const ControlOutcome& out,std::string& data) {
    char buf[96];
    std::snprintf(buf,sizeof(buf),R"("dim_s":%d,"off_s":%d)",int(out.dim_s),int(out.off_s));
    data+=buf;
}

} // namespace

const char* control_action_name(ControlAction action) {
    switch (action) {
        case ControlAction::SetVolume: return "set_volume";
        case ControlAction::AdjustVolume: return "adjust_volume";
        case ControlAction::SetMute: return "set_mute";
        case ControlAction::ResetAudio: return "reset_audio";
        case ControlAction::GetStatus: return "get_status";
        case ControlAction::SetBrightness: return "set_brightness";
        case ControlAction::AdjustBrightness: return "adjust_brightness";
        case ControlAction::SetScreen: return "set_screen";
        case ControlAction::SetDisplayPolicy: return "set_display_policy";
        case ControlAction::SetCaptions: return "set_captions";
        case ControlAction::SavePreferences: return "save_preferences";
        case ControlAction::ShowPage: return "show_page";
        case ControlAction::SetScene: return "set_scene";
        case ControlAction::SetLed: return "set_led";
        default: return "";
    }
}
const char* control_section_name(ControlSection section) {
    switch (section) {
        case ControlSection::Audio: return "audio";
        case ControlSection::Display: return "display";
        case ControlSection::Network: return "network";
        case ControlSection::System: return "system";
        case ControlSection::Battery: return "battery";
        default: return "summary";
    }
}
const char* control_page_name(ControlPage page) {
    switch (page) {
        case ControlPage::Device: return "device";
        case ControlPage::Clock: return "clock";
        case ControlPage::Weather: return "weather";
        case ControlPage::Calendar: return "calendar";
        default: return "";
    }
}
const char* control_scene_name(ControlScene scene) {
    switch (scene) {
        case ControlScene::Quiet: return "quiet";
        case ControlScene::Night: return "night";
        case ControlScene::Eco: return "eco";
        case ControlScene::Sleep: return "sleep";
        case ControlScene::Study: return "study";
        case ControlScene::Story: return "story";
        default: return "normal";
    }
}
const char* control_led_mode_name(ControlLedMode mode) {
    switch (mode) {
        case ControlLedMode::Solid: return "solid";
        case ControlLedMode::Breath: return "breath";
        case ControlLedMode::Rainbow: return "rainbow";
        case ControlLedMode::Status: return "status";
        case ControlLedMode::Night: return "night";
        default: return "off";
    }
}
const char* control_led_color_name(ControlLedColor color) {
    switch (color) {
        case ControlLedColor::Red: return "red";
        case ControlLedColor::Orange: return "orange";
        case ControlLedColor::Yellow: return "yellow";
        case ControlLedColor::Green: return "green";
        case ControlLedColor::Cyan: return "cyan";
        case ControlLedColor::Blue: return "blue";
        case ControlLedColor::Purple: return "purple";
        case ControlLedColor::Pink: return "pink";
        case ControlLedColor::White: return "white";
        default: return "warm";
    }
}
const char* control_scope_name(ControlScope scope) {
    switch (scope) {
        case ControlScope::Preference: return "preference";
        case ControlScope::Session: return "session";
        case ControlScope::Scene: return "scene";
        default: return "boot";
    }
}

bool parse_control_command(const void* root_json,uint32_t now,ControlCommand& out) {
    return parse_core(static_cast<const cJSON*>(root_json),true,now,out);
}

bool parse_http_control_command(const char* body,size_t length,uint32_t now,ControlCommand& out) {
    if (!body || !length || length>2048 || std::memchr(body,0,length)) return false;
    std::string text(body,length);
    std::unique_ptr<cJSON,decltype(&cJSON_Delete)> root(
        cJSON_ParseWithOpts(text.c_str(),nullptr,true),cJSON_Delete);
    if (!root) return false;
    if (!parse_core(root.get(),false,now,out)) return false;
    // Each web/API request needs its own id so the dedup table does not treat
    // later web commands as replays/conflicts of the first "web" request.
    static uint32_t sequence=0;
    std::snprintf(out.request_id,sizeof(out.request_id),"web_%u",unsigned(++sequence));
    return true;
}

int control_percent_from_raw(int raw) {
    if (raw<=0) return 0;
    return clamp_int((raw*100+40)/80,0,100);
}
int control_raw_from_percent(int percent) {
    if (percent<=0) return 0;
    return clamp_int((percent*80+50)/100,1,80);
}

int control_effective_volume_percent(const ControlState& state) {
    int pct=control_percent_from_raw(state.prefs.volume_raw);
    const int cap=scene_volume_cap(state.scene);
    if (state.scene!=ControlScene::Normal && state.scene_volume)
        pct=state.scene_volume_pct;
    if (cap>0) pct=std::min(pct,cap);
    if (state.session_volume) {
        int session=state.session_volume_pct;
        if (cap>0) session=std::min(session,cap);
        pct=session;
    }
    return clamp_int(pct,0,100);
}
int control_effective_volume_raw(const ControlState& state) {
    return control_raw_from_percent(control_effective_volume_percent(state));
}
int control_effective_brightness(const ControlState& state) {
    int bri=clamp_int(state.prefs.brightness,1,100);
    const int cap=scene_brightness_cap(state.scene);
    if (state.scene!=ControlScene::Normal && state.scene_brightness)
        bri=state.scene_brightness_pct;
    if (cap>0) bri=std::min(bri,cap);
    if (state.session_brightness) {
        int session=state.session_brightness_pct;
        if (cap>0) session=std::min(session,cap);
        bri=session;
    }
    return clamp_int(bri,1,100);
}
uint32_t control_effective_dim_s(const ControlState& state) {
    if (state.scene==ControlScene::Night || state.scene==ControlScene::Eco) return 15;
    return state.prefs.dim_s;
}
uint32_t control_effective_off_s(const ControlState& state) {
    if (state.scene==ControlScene::Night || state.scene==ControlScene::Eco) return 60;
    return state.prefs.off_s;
}
bool control_effective_captions(const ControlState& state) {
    if (state.session_captions>=0) return state.session_captions!=0;
    return state.prefs.captions!=0;
}
bool control_screen_should_be_on(const ControlState& state,bool session_active) {
    if (state.manual_off) return false;
    if (state.scene==ControlScene::Sleep && !session_active) return false;
    return true;
}
bool control_audio_gate_open(const ControlState& state) {
    return !state.muted && control_effective_volume_raw(state)>0;
}
bool control_scene_is_quiet(const ControlState& state,ControlScene scene) {
    return state.scene==scene;
}

bool control_led_scene_blocked(const ControlState& state) {
    return state.scene==ControlScene::Quiet || state.scene==ControlScene::Night ||
        state.scene==ControlScene::Study || state.scene==ControlScene::Sleep;
}

static ControlLedRgb led_color_rgb(ControlLedColor color) {
    switch (color) {
        case ControlLedColor::Red: return {220,20,10};
        case ControlLedColor::Orange: return {255,90,0};
        case ControlLedColor::Yellow: return {230,180,0};
        case ControlLedColor::Green: return {0,200,40};
        case ControlLedColor::Cyan: return {0,180,200};
        case ControlLedColor::Blue: return {0,60,255};
        case ControlLedColor::Purple: return {150,0,220};
        case ControlLedColor::Pink: return {255,50,140};
        case ControlLedColor::White: return {220,220,220};
        default: return {255,170,70};
    }
}

static ControlLedRgb scale_led(ControlLedRgb rgb,int percent) {
    if (percent<0) percent=0;
    if (percent>100) percent=100;
    return {
        uint8_t(int(rgb.r)*percent/100),
        uint8_t(int(rgb.g)*percent/100),
        uint8_t(int(rgb.b)*percent/100),
    };
}

static ControlLedRgb hue_led(int hue) {
    hue=((hue%360)+360)%360;
    const int sector=hue/60;
    const int f=hue%60;
    const int v=255;
    const int p=0;
    const int q=v*(60-f)/60;
    const int t=v*f/60;
    switch (sector) {
        case 0: return {uint8_t(v),uint8_t(t),uint8_t(p)};
        case 1: return {uint8_t(q),uint8_t(v),uint8_t(p)};
        case 2: return {uint8_t(p),uint8_t(v),uint8_t(t)};
        case 3: return {uint8_t(p),uint8_t(q),uint8_t(v)};
        case 4: return {uint8_t(t),uint8_t(p),uint8_t(v)};
        default: return {uint8_t(v),uint8_t(p),uint8_t(q)};
    }
}

ControlLedRgb control_led_output(const ControlState& state,uint32_t now_ms,int phase_code) {
    if (control_led_scene_blocked(state) || state.led_mode==ControlLedMode::Off)
        return {};
    const int brightness=state.led_brightness<1?1:state.led_brightness>100?100:state.led_brightness;
    switch (state.led_mode) {
        case ControlLedMode::Solid:
            return scale_led(led_color_rgb(state.led_color),brightness);
        case ControlLedMode::Night:
            return scale_led(led_color_rgb(state.led_color),std::min(brightness,15));
        case ControlLedMode::Breath: {
            const uint32_t phase=now_ms%2000u;
            const int wave=phase<1000u?int(phase)/10:int(2000u-phase)/10; // 0..100
            const int level=10+(brightness*wave*9/10)/100; // never fully off
            return scale_led(led_color_rgb(state.led_color),std::min(100,level));
        }
        case ControlLedMode::Rainbow: {
            const int hue=int((now_ms/20u)%360u);
            return scale_led(hue_led(hue),brightness);
        }
        case ControlLedMode::Status: {
            ControlLedRgb rgb{};
            if (phase_code==4) rgb={220,0,0};          // fault
            else if (phase_code==1) rgb={0,60,255};   // listen
            else if (phase_code==2) rgb={150,0,220};  // thinking/recognizing
            else if (phase_code==3) rgb={0,200,40};   // playing
            else return {};
            return scale_led(rgb,std::max(30,std::min(80,brightness)));
        }
        default:
            return {};
    }
}

void control_init(ControlState& state,const ControlPreferences* loaded,int legacy_volume_raw,uint32_t now) {
    state=ControlState{};
    state.revision=1;
    bool loaded_valid=loaded && valid_pref_values(*loaded);
    if (loaded_valid) {
        state.prefs=*loaded;
        state.saved=*loaded;
        state.dirty=false;
        state.resume_raw=state.prefs.volume_raw>0?state.prefs.volume_raw:60;
        state.muted=state.prefs.volume_raw==0;
        if (state.muted) state.prefs.volume_raw=60;
    } else {
        const int raw=clamp_int(legacy_volume_raw,0,80);
        state.prefs.volume_raw=raw>0?raw:60;
        state.prefs.brightness=50;
        state.prefs.dim_s=60;
        state.prefs.off_s=0;
        state.prefs.captions=1;
        state.prefs.saved_revision=0;
        state.saved=state.prefs;
        state.muted=raw==0;
        state.resume_raw=state.prefs.volume_raw;
        // 迁移来源也需要落盘一次；标记为待合并写入。
        state.dirty=true;
        state.dirty_since=now;
        state.dirty_revision=state.revision;
    }
}

ControlOutcome control_failure(const ControlState& state,const ControlCommand& cmd,const char* code) {
    ControlOutcome out;
    out.success=false;
    set_code(out,code?code:"hardware_error");
    out.action=cmd.action;
    out.revision=state.revision;
    set_persistence(out,"none");
    if (cmd.action==ControlAction::GetStatus) out.has_section=true;
    out.section=cmd.section;
    if (cmd.action==ControlAction::SavePreferences) {
        out.has_section=true;
        out.section=cmd.section;
        set_persistence(out,!std::strcmp(out.code,"storage_error")?"failed":"none");
    }
    return out;
}

ControlOutcome control_execute(ControlState& state,const ControlCommand& cmd,uint32_t now) {
    ControlOutcome out;
    out.action=cmd.action;
    out.revision=state.revision;
    out.params_hash=command_hash(cmd);
    if (!cmd.valid) {
        ControlOutcome failed=control_failure(state,cmd,cmd.error_code[0]?cmd.error_code:"invalid_params");
        failed.params_hash=out.params_hash;
        return failed;
    }

    switch (cmd.action) {
        case ControlAction::SetVolume:
        case ControlAction::AdjustVolume: {
            const int old_pct=control_effective_volume_percent(state);
            const int old_raw=control_effective_volume_raw(state);
            bool changed=false;
            if (cmd.action==ControlAction::SetVolume) {
                const int percent=cmd.value;
                const int raw=control_raw_from_percent(percent);
                if (cmd.scope==ControlScope::Preference) {
                    if (state.prefs.volume_raw!=raw) {
                        state.prefs.volume_raw=raw;
                        mark_pref_change(state,now);
                        changed=true;
                    }
                } else if (cmd.scope==ControlScope::Session) {
                    int target=percent;
                    const int cap=scene_volume_cap(state.scene);
                    if (cap>0) target=std::min(target,cap);
                    if (!state.session_volume || state.session_volume_pct!=target) {
                        state.session_volume=true;
                        state.session_volume_pct=target;
                        mark_boot_change(state);
                        changed=true;
                    }
                } else if (cmd.scope==ControlScope::Scene) {
                    if (state.scene==ControlScene::Normal) {
                        ControlOutcome failed=control_failure(state,cmd,"invalid_params");
                        failed.params_hash=out.params_hash;
                        return failed;
                    }
                    int target=percent;
                    const int cap=scene_volume_cap(state.scene);
                    if (cap>0) target=std::min(target,cap);
                    if (!state.scene_volume || state.scene_volume_pct!=target) {
                        state.scene_volume=true;
                        state.scene_volume_pct=target;
                        mark_boot_change(state);
                        changed=true;
                    }
                } else {
                    ControlOutcome failed=control_failure(state,cmd,"invalid_params");
                    failed.params_hash=out.params_hash;
                    return failed;
                }
            } else {
                const int delta=cmd.value;
                if (cmd.scope==ControlScope::Preference) {
                    const int base=control_percent_from_raw(state.prefs.volume_raw);
                    const int target=clamp_int(base+delta,1,100);
                    if (target!=base) {
                        state.prefs.volume_raw=control_raw_from_percent(target);
                        mark_pref_change(state,now);
                        changed=true;
                    }
                } else if (cmd.scope==ControlScope::Session) {
                    const int base=old_pct>0?old_pct:1;
                    int target=clamp_int(base+delta,1,100);
                    const int cap=scene_volume_cap(state.scene);
                    if (cap>0) target=std::min(target,cap);
                    if (!state.session_volume || state.session_volume_pct!=target) {
                        if (!(target==old_pct && !state.session_volume)) {
                            state.session_volume=true;
                            state.session_volume_pct=target;
                            mark_boot_change(state);
                            changed=true;
                        }
                    }
                } else if (cmd.scope==ControlScope::Scene) {
                    if (state.scene==ControlScene::Normal) {
                        ControlOutcome failed=control_failure(state,cmd,"invalid_params");
                        failed.params_hash=out.params_hash;
                        return failed;
                    }
                    const int base=old_pct>0?old_pct:1;
                    int target=clamp_int(base+delta,1,100);
                    const int cap=scene_volume_cap(state.scene);
                    if (cap>0) target=std::min(target,cap);
                    if (!state.scene_volume || state.scene_volume_pct!=target) {
                        if (!(target==old_pct && !state.scene_volume)) {
                            state.scene_volume=true;
                            state.scene_volume_pct=target;
                            mark_boot_change(state);
                            changed=true;
                        }
                    }
                } else {
                    ControlOutcome failed=control_failure(state,cmd,"invalid_params");
                    failed.params_hash=out.params_hash;
                    return failed;
                }
            }
            const int new_raw=control_effective_volume_raw(state);
            if (state.muted) state.resume_raw=new_raw>0?new_raw:60;
            else state.resume_raw=new_raw>0?new_raw:state.resume_raw;
            out.success=true;
            set_code(out,(changed || old_raw!=new_raw || old_pct!=control_effective_volume_percent(state))?"ok":"unchanged");
            out.changed=out.code[0]=='o';
            out.revision=state.revision;
            set_persistence(out,persistence_for(state,cmd.scope,cmd.persist));
            fill_audio(state,out);
            if (old_pct!=control_effective_volume_percent(state) || old_raw!=control_effective_volume_raw(state)) {
                // ensure code ok when only effective changed (e.g. session without state? shouldn't happen)
                if (!out.changed) { set_code(out,"ok"); out.changed=true; }
            }
            break;
        }
        case ControlAction::SetMute: {
            const bool enable=cmd.flag;
            if (enable) {
                if (state.muted) {
                    out.success=true; set_code(out,"unchanged"); set_persistence(out,"none");
                    fill_audio(state,out);
                    break;
                }
                const int raw=control_effective_volume_raw(state);
                if (raw>0) state.resume_raw=raw;
                state.muted=true;
                mark_boot_change(state);
                out.success=true; set_code(out,"ok"); out.changed=true;
            } else {
                if (!state.muted) {
                    out.success=true; set_code(out,"unchanged"); set_persistence(out,"none");
                    fill_audio(state,out);
                    break;
                }
                state.muted=false;
                mark_boot_change(state);
                const int raw=control_effective_volume_raw(state);
                if (raw>0) state.resume_raw=raw;
                out.success=true; set_code(out,"ok"); out.changed=true;
            }
            out.revision=state.revision;
            set_persistence(out,"none");
            fill_audio(state,out);
            break;
        }
        case ControlAction::ResetAudio: {
            const bool was_default=state.prefs.volume_raw==60 && !state.session_volume && !state.scene_volume;
            if (was_default) {
                out.success=true; set_code(out,"unchanged"); set_persistence(out,persistence_for(state,ControlScope::Preference,true));
                fill_audio(state,out);
                break;
            }
            state.prefs.volume_raw=60;
            state.session_volume=false;
            state.session_volume_pct=0;
            state.scene_volume=false;
            state.scene_volume_pct=0;
            mark_pref_change(state,now);
            const int raw=control_effective_volume_raw(state);
            if (state.muted) state.resume_raw=raw>0?raw:60;
            else state.resume_raw=raw>0?raw:60;
            out.success=true; set_code(out,"ok"); out.changed=true;
            out.revision=state.revision;
            set_persistence(out,persistence_for(state,ControlScope::Preference,true));
            fill_audio(state,out);
            break;
        }
        case ControlAction::GetStatus: {
            out.success=true;
            set_code(out,"ok");
            set_persistence(out,"none");
            out.has_section=true;
            out.section=cmd.section;
            out.revision=state.revision;
            if (cmd.section==ControlSection::Audio) fill_audio(state,out);
            else if (cmd.section==ControlSection::Display) fill_display(state,out);
            // Battery could not be read in time; fill the reading in voice.cpp
            // once the hardware ADC returns a valid sample.
            break;
        }
        case ControlAction::SetBrightness:
        case ControlAction::AdjustBrightness: {
            const int old_bri=control_effective_brightness(state);
            bool changed=false;
            if (cmd.action==ControlAction::SetBrightness) {
                const int percent=cmd.value;
                if (cmd.scope==ControlScope::Preference) {
                    if (state.prefs.brightness!=percent) {
                        state.prefs.brightness=percent;
                        mark_pref_change(state,now);
                        changed=true;
                    }
                } else if (cmd.scope==ControlScope::Session) {
                    int target=percent;
                    const int cap=scene_brightness_cap(state.scene);
                    if (cap>0) target=std::min(target,cap);
                    if (!state.session_brightness || state.session_brightness_pct!=target) {
                        state.session_brightness=true;
                        state.session_brightness_pct=target;
                        mark_boot_change(state);
                        changed=true;
                    }
                } else if (cmd.scope==ControlScope::Scene) {
                    if (state.scene==ControlScene::Normal) {
                        ControlOutcome failed=control_failure(state,cmd,"invalid_params");
                        failed.params_hash=out.params_hash;
                        return failed;
                    }
                    int target=percent;
                    const int cap=scene_brightness_cap(state.scene);
                    if (cap>0) target=std::min(target,cap);
                    if (!state.scene_brightness || state.scene_brightness_pct!=target) {
                        state.scene_brightness=true;
                        state.scene_brightness_pct=target;
                        mark_boot_change(state);
                        changed=true;
                    }
                } else {
                    ControlOutcome failed=control_failure(state,cmd,"invalid_params");
                    failed.params_hash=out.params_hash;
                    return failed;
                }
            } else {
                const int delta=cmd.value;
                if (cmd.scope==ControlScope::Preference) {
                    const int base=state.prefs.brightness;
                    const int target=clamp_int(base+delta,1,100);
                    if (target!=base) {
                        state.prefs.brightness=target;
                        mark_pref_change(state,now);
                        changed=true;
                    }
                } else if (cmd.scope==ControlScope::Session) {
                    int target=clamp_int(old_bri+delta,1,100);
                    const int cap=scene_brightness_cap(state.scene);
                    if (cap>0) target=std::min(target,cap);
                    if (!state.session_brightness || state.session_brightness_pct!=target) {
                        if (!(target==old_bri && !state.session_brightness)) {
                            state.session_brightness=true;
                            state.session_brightness_pct=target;
                            mark_boot_change(state);
                            changed=true;
                        }
                    }
                } else if (cmd.scope==ControlScope::Scene) {
                    if (state.scene==ControlScene::Normal) {
                        ControlOutcome failed=control_failure(state,cmd,"invalid_params");
                        failed.params_hash=out.params_hash;
                        return failed;
                    }
                    int target=clamp_int(old_bri+delta,1,100);
                    const int cap=scene_brightness_cap(state.scene);
                    if (cap>0) target=std::min(target,cap);
                    if (!state.scene_brightness || state.scene_brightness_pct!=target) {
                        if (!(target==old_bri && !state.scene_brightness)) {
                            state.scene_brightness=true;
                            state.scene_brightness_pct=target;
                            mark_boot_change(state);
                            changed=true;
                        }
                    }
                } else {
                    ControlOutcome failed=control_failure(state,cmd,"invalid_params");
                    failed.params_hash=out.params_hash;
                    return failed;
                }
            }
            const int new_bri=control_effective_brightness(state);
            out.success=true;
            set_code(out,(changed || old_bri!=new_bri)?"ok":"unchanged");
            out.changed=out.code[0]=='o';
            out.revision=state.revision;
            set_persistence(out,persistence_for(state,cmd.scope,cmd.persist));
            fill_display(state,out);
            break;
        }
        case ControlAction::SetScreen: {
            const bool want_on=cmd.flag;
            if (want_on==!state.manual_off) {
                out.success=true; set_code(out,"unchanged"); set_persistence(out,"none");
                fill_display(state,out);
                break;
            }
            state.manual_off=!want_on;
            mark_boot_change(state);
            out.success=true; set_code(out,"ok"); out.changed=true;
            set_persistence(out,"none");
            out.revision=state.revision;
            out.has_screen=true;
            out.brightness=control_effective_brightness(state);
            out.on=!state.manual_off;
            out.dimmed=false;
            break;
        }
        case ControlAction::SetCaptions: {
            const bool enable=cmd.flag;
            const bool old_effective=control_effective_captions(state);
            bool changed=false;
            if (cmd.scope==ControlScope::Session) {
                const int8_t target=enable?1:0;
                if (state.session_captions!=target) {
                    state.session_captions=target;
                    mark_boot_change(state);
                    changed=true;
                }
            } else {
                const uint8_t target=enable?1:0;
                if (state.prefs.captions!=target) {
                    state.prefs.captions=target;
                    mark_pref_change(state,now);
                    changed=true;
                }
            }
            out.success=true;
            set_code(out,(changed || old_effective!=control_effective_captions(state))?"ok":"unchanged");
            out.changed=out.code[0]=='o';
            out.revision=state.revision;
            set_persistence(out,persistence_for(state,cmd.scope,cmd.persist));
            out.has_enabled=true;
            out.enabled=control_effective_captions(state);
            break;
        }
        case ControlAction::SetDisplayPolicy: {
            uint32_t dim=state.prefs.dim_s, off=state.prefs.off_s;
            if (cmd.has_value) dim=uint32_t(cmd.value);
            if (cmd.has_value2) off=uint32_t(cmd.value2);
            if (dim && off && dim>=off) {
                ControlOutcome failed=control_failure(state,cmd,"invalid_params");
                failed.params_hash=out.params_hash;
                return failed;
            }
            if (dim==state.prefs.dim_s && off==state.prefs.off_s) {
                out.success=true; set_code(out,"unchanged");
                set_persistence(out,persistence_for(state,ControlScope::Preference,true));
                out.revision=state.revision;
                out.has_policy=true;
                out.dim_s=int32_t(control_effective_dim_s(state));
                out.off_s=int32_t(control_effective_off_s(state));
                break;
            }
            state.prefs.dim_s=dim;
            state.prefs.off_s=off;
            mark_pref_change(state,now);
            out.success=true; set_code(out,"ok"); out.changed=true;
            out.revision=state.revision;
            set_persistence(out,cmd.scope==ControlScope::Preference && cmd.persist
                ? persistence_for(state,cmd.scope,cmd.persist):"none");
            out.has_policy=true;
            out.dim_s=int32_t(control_effective_dim_s(state));
            out.off_s=int32_t(control_effective_off_s(state));
            break;
        }
        case ControlAction::SavePreferences: {
            out.has_section=true;
            out.section=cmd.section;
            if (cmd.has_if_revision && cmd.if_revision!=state.revision) {
                ControlOutcome failed=control_failure(state,cmd,"revision_conflict");
                failed.has_section=true;
                failed.section=cmd.section;
                failed.params_hash=out.params_hash;
                return failed;
            }
            out.success=true;
            set_code(out,"ok");
            out.needs_save=true;
            out.revision=state.revision;
            set_persistence(out,state.dirty?"pending":"saved");
            if (cmd.section==ControlSection::Audio) {
                fill_audio(state,out);
            } else {
                out.has_screen=true;
                out.brightness=control_effective_brightness(state);
                out.on=!state.manual_off;
                out.has_policy=true;
                out.dim_s=int32_t(control_effective_dim_s(state));
                out.off_s=int32_t(control_effective_off_s(state));
            }
            break;
        }
        case ControlAction::ShowPage: {
            out.success=true;
            set_code(out,"scheduled");
            out.page=cmd.page;
            out.page_scheduled=true;
            out.revision=state.revision;
            set_persistence(out,"none");
            break;
        }
        case ControlAction::SetScene: {
            const ControlScene target=cmd.scene;
            if (target==state.scene) {
                out.success=true; set_code(out,"unchanged");
                set_persistence(out,"none");
                out.scene=state.scene;
                out.revision=state.revision;
                out.scene_scheduled=state.scene==ControlScene::Sleep;
                if (out.scene_scheduled) set_code(out,"scheduled");
                break;
            }
            state.scene=target;
            state.scene_volume=false;
            state.scene_volume_pct=0;
            state.scene_brightness=false;
            state.scene_brightness_pct=0;
            mark_boot_change(state);
            out.scene=target;
            out.revision=state.revision;
            set_persistence(out,"none");
            out.success=true;
            out.changed=true;
            if (target==ControlScene::Sleep) {
                set_code(out,"scheduled");
                out.scene_scheduled=true;
            } else {
                set_code(out,"ok");
            }
            break;
        }
        case ControlAction::SetLed: {
            bool changed=false;
            if (cmd.has_led_mode) {
                if (state.led_mode!=cmd.led_mode) { state.led_mode=cmd.led_mode; changed=true; }
            }
            if (cmd.has_led_color) {
                if (state.led_color!=cmd.led_color) { state.led_color=cmd.led_color; changed=true; }
                if (cmd.has_led_mode==false && state.led_mode==ControlLedMode::Off) {
                    state.led_mode=ControlLedMode::Solid;
                    changed=true;
                }
            }
            if (cmd.has_led_brightness) {
                const int target=clamp_int(cmd.led_brightness,1,100);
                if (state.led_brightness!=target) { state.led_brightness=target; changed=true; }
            }
            if (cmd.has_led_delta) {
                const int target=clamp_int(state.led_brightness+cmd.led_delta,1,100);
                if (state.led_brightness!=target) { state.led_brightness=target; changed=true; }
            }
            if (changed) mark_boot_change(state);
            out.success=true;
            set_code(out,changed?"ok":"unchanged");
            out.changed=changed;
            out.revision=state.revision;
            set_persistence(out,"none");
            out.has_led=true;
            out.led_mode=state.led_mode;
            out.led_color=state.led_color;
            out.led_brightness=state.led_brightness;
            out.led_on=state.led_mode!=ControlLedMode::Off && !control_led_scene_blocked(state) &&
                state.led_brightness>0;
            break;
        }
        default: {
            ControlOutcome failed=control_failure(state,cmd,"unsupported");
            failed.params_hash=out.params_hash;
            return failed;
        }
    }
    return out;
}

void control_commit_save(ControlState& state,ControlSection section,bool ok,uint32_t now) {
    (void)section; (void)now;
    if (ok) {
        const uint32_t saved_rev=state.dirty_revision?state.dirty_revision:state.revision;
        state.prefs.saved_revision=saved_rev;
        state.saved=state.prefs;
        state.dirty=false;
        state.save_failed=false;
    } else {
        state.save_failed=true;
    }
}

bool control_should_commit(const ControlState& state,uint32_t now,uint32_t delay_ms) {
    if (!state.dirty) return false;
    return now-state.dirty_since>=delay_ms;
}

void control_reset_session(ControlState& state,uint32_t now) {
    (void)now;
    bool changed=false;
    if (state.session_volume) { state.session_volume=false; state.session_volume_pct=0; changed=true; }
    if (state.session_brightness) { state.session_brightness=false; state.session_brightness_pct=0; changed=true; }
    if (state.session_captions>=0) { state.session_captions=-1; changed=true; }
    if (changed) mark_boot_change(state);
}

void control_wake(ControlState& state,uint32_t now) {
    (void)now;
    if (state.scene==ControlScene::Sleep) {
        state.scene=ControlScene::Normal;
        state.scene_volume=false; state.scene_volume_pct=0;
        state.scene_brightness=false; state.scene_brightness_pct=0;
        mark_boot_change(state);
    }
}

ControlDedupResult control_dedup_lookup(const ControlDedupLog& log,const ControlCommand& cmd,uint32_t now,ControlOutcome& out) {
    for (const auto& e:log.entries) {
        if (!e.valid) continue;
        if (now-e.at_ms>kDedupTtlMs) continue;
        if (std::strcmp(e.request_id,cmd.request_id)) continue;
        const uint32_t hash=command_hash(cmd);
        if (e.turn_id==cmd.turn_id && e.action==uint8_t(cmd.action) &&
            e.params_hash==hash && e.persist==cmd.persist) {
            out=e.outcome;
            return ControlDedupResult::Replay;
        }
        return ControlDedupResult::Conflict;
    }
    return ControlDedupResult::None;
}

void control_dedup_record(ControlDedupLog& log,const ControlCommand& cmd,const ControlOutcome& outcome,uint32_t now) {
    ControlDedupEntry* slot=nullptr;
    for (auto& e:log.entries) {
        if (e.valid && now-e.at_ms<=kDedupTtlMs && !std::strcmp(e.request_id,cmd.request_id)) {
            slot=&e; break;
        }
    }
    if (!slot) {
        for (int i=0;i<8;++i) {
            auto& e=log.entries[(log.next+i)%8];
            if (!e.valid || now-e.at_ms>kDedupTtlMs) { slot=&e; log.next=uint32_t(((log.next+i)%8)+1)%8; break; }
        }
    }
    if (!slot) {
        slot=&log.entries[log.next%8];
        log.next=(log.next+1)%8;
    }
    *slot=ControlDedupEntry{};
    slot->valid=true;
    std::snprintf(slot->request_id,sizeof(slot->request_id),"%s",cmd.request_id);
    slot->turn_id=cmd.turn_id;
    slot->action=uint8_t(cmd.action);
    slot->params_hash=command_hash(cmd);
    slot->persist=cmd.persist;
    slot->at_ms=now;
    slot->outcome=outcome;
}

void control_dedup_clear(ControlDedupLog& log) {
    log=ControlDedupLog{};
}

bool control_json_fits(const std::string& json,size_t limit) {
    return json.size()<=limit;
}

std::string control_format_result(const ControlCommand& cmd,const ControlOutcome& outcome,uint32_t elapsed_ms) {
    std::string json;
    json.reserve(384);
    json+="{\"type\":\"device.command.result\",\"request_id\":\"";
    json+=escape_json(cmd.request_id);
    char buf[160];
    std::snprintf(buf,sizeof(buf),
        "\",\"turn_id\":%u,\"action\":\"%s\",\"success\":%s,\"code\":\"%s\",\"data\":{",
        unsigned(cmd.turn_id),escape_json(cmd.action_name).c_str(),
        outcome.success?"true":"false",escape_json(outcome.code).c_str());
    json+=buf;
    bool first=true;
    auto comma=[&]() { if (!first) json+=','; first=false; };
    if (outcome.has_audio) {
        comma();
        append_audio_data(outcome,json);
    }
    if (outcome.has_screen) {
        comma();
        append_screen_data(outcome,json);
    }
    if (outcome.has_policy) {
        comma();
        append_policy_data(outcome,json);
    }
    if (outcome.has_enabled) {
        comma();
        std::snprintf(buf,sizeof(buf),R"("enabled":%s)",outcome.enabled?"true":"false");
        json+=buf;
    }
    if (outcome.has_led) {
        comma();
        std::snprintf(buf,sizeof(buf),
            R"("led_on":%s,"led_mode":"%s","led_color":"%s","led_brightness":%d)",
            outcome.led_on?"true":"false",control_led_mode_name(outcome.led_mode),
            control_led_color_name(outcome.led_color),int(outcome.led_brightness));
        json+=buf;
    }
    if (outcome.has_section) {
        comma();
        json+="\"section\":\"";
        json+=control_section_name(outcome.section);
        json+="\"";
    }
    if (outcome.page!=ControlPage::None) {
        comma();
        json+="\"page\":\"";
        json+=control_page_name(outcome.page);
        json+="\"";
    }
    if (cmd.action==ControlAction::SetScene || outcome.scene!=ControlScene::Normal) {
        comma();
        json+="\"scene\":\"";
        json+=control_scene_name(outcome.scene);
        json+="\"";
    }
    if (outcome.has_rssi) {
        comma();
        std::snprintf(buf,sizeof(buf),R"("rssi":%d)",int(outcome.rssi));
        json+=buf;
    }
    if (outcome.has_uptime) {
        comma();
        std::snprintf(buf,sizeof(buf),R"("uptime_s":%u)",unsigned(outcome.uptime_s));
        json+=buf;
    }
    if (outcome.has_battery) {
        comma();
        std::snprintf(buf,sizeof(buf),R"("percent":%d)",int(outcome.battery_percent));
        json+=buf;
    }
    if (outcome.summary[0]) {
        comma();
        json+="\"summary\":\"";
        json+=escape_json(outcome.summary);
        json+="\"";
    }
    comma();
    std::snprintf(buf,sizeof(buf),R"("revision":%u})",unsigned(outcome.revision));
    json+=buf;
    std::snprintf(buf,sizeof(buf),R"(,"persistence":"%s","elapsed_ms":%u})",
        escape_json(outcome.persistence).c_str(),
        unsigned(elapsed_ms));
    json+=buf;
    return json;
}

std::string control_format_hello(const ControlState& state,uint32_t extra_features,
                                 const char* firmware_version) {
    std::string features="\"audio\",\"display\",\"status\",\"scene_basic\"";
    if (extra_features & kControlFeatureLed) features+=",\"led\"";
    if (extra_features & kControlFeatureWeatherPage) features+=",\"weather_page\"";
    if (extra_features & kControlFeatureCalendarPage) features+=",\"calendar_page\"";
    if (extra_features & kControlFeatureBattery) features+=",\"battery\"";
    std::string version;
    if (firmware_version && *firmware_version) {
        version="\"firmware_version\":\"";
        version+=escape_json(firmware_version);
        version+="\",";
    }
    char buf[768];
    std::snprintf(buf,sizeof(buf),
        R"({"type":"hello","config":{"version":2,%s"capabilities":["turn_v1","text_delta_v1","cancel_v1","playback_report_v1","control_v1"],"audio":{"to_server":{"format":"pcm","sample_rate":16000,"channels":1,"frame_duration":20},"from_server":{"format":"pcm","sample_rate":16000,"channels":1,"frame_duration":20}},"control":{"features":[%s],"muted":%s,"revision":%u,"scene":"%s"}}})",
        version.c_str(),features.c_str(),state.muted?"true":"false",unsigned(state.revision),
        control_scene_name(state.scene));
    return std::string(buf);
}

} // namespace yee
