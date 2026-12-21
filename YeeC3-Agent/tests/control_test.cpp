#include "control.hpp"
#include "session.hpp"
#include "cJSON.h"
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <string>
using namespace yee;

#define CHECK(x) do { if (!(x)) { std::fprintf(stderr,"line %d: %s\n",__LINE__,#x); std::exit(1); } } while(0)

static ControlCommand parse(const char* json,uint32_t now=100) {
    std::unique_ptr<cJSON,decltype(&cJSON_Delete)> root(cJSON_Parse(json),cJSON_Delete);
    CHECK(root!=nullptr);
    ControlCommand cmd{};
    CHECK(parse_control_command(root.get(),now,cmd));
    return cmd;
}

static ControlCommand cmd_volume(const char* action,int value,const char* scope,bool persist) {
    char buf[512];
    std::snprintf(buf,sizeof(buf),
        R"({"type":"agent.command","action":"%s","request_id":"c_1","turn_id":1,"params":{"%s":%d},"persist":%s,"scope":"%s","ttl_ms":1200})",
        action,!std::strcmp(action,"set_volume")||!std::strcmp(action,"set_brightness")?"percent":"delta",
        value,persist?"true":"false",scope);
    return parse(buf);
}

static void session_event(Session& s,const char* text,uint32_t now) {
    CHECK(s.receive(1,reinterpret_cast<const uint8_t*>(text),std::strlen(text),true,now)==Result::Ok);
}

static void engine_test() {
    ControlState state;
    control_init(state,nullptr,60,10);
    CHECK(state.revision==1 && state.prefs.volume_raw==60 && state.dirty);
    CHECK(control_effective_volume_percent(state)==75);
    CHECK(control_effective_brightness(state)==50);
    CHECK(control_effective_dim_s(state)==60 && control_effective_off_s(state)==0);
    CHECK(control_effective_captions(state));

    // migration should be committed after 3 s
    CHECK(!control_should_commit(state,1000));
    CHECK(control_should_commit(state,3010));
    ControlPreferences migrated=state.prefs;
    migrated.saved_revision=state.dirty_revision;
    control_commit_save(state,ControlSection::Audio,true,20);
    CHECK(!state.dirty && !control_should_commit(state,9000));

    auto out=control_execute(state,cmd_volume("set_volume",50,"preference",true),1000);
    CHECK(out.success && !std::strcmp(out.code,"ok"));
    CHECK(out.percent==50 && out.volume==40 && !out.muted && out.resume_percent==50);
    CHECK(state.prefs.volume_raw==40 && out.revision==2);
    CHECK(!std::strcmp(out.persistence,"pending"));
    const uint32_t rev=state.revision;
    auto again=control_execute(state,cmd_volume("set_volume",50,"preference",true),1100);
    CHECK(again.success && !std::strcmp(again.code,"unchanged") && again.percent==50);
    CHECK(state.revision==rev);

    out=control_execute(state,cmd_volume("adjust_volume",10,"preference",true),1200);
    CHECK(out.success && out.percent==60 && out.volume==48 && out.resume_percent==60);

    // clamp at maximum returns actual value and unchanged
    out=control_execute(state,cmd_volume("set_volume",100,"preference",true),1300);
    CHECK(out.success && out.percent==100 && out.volume==80);
    const uint32_t max_rev=state.revision;
    out=control_execute(state,cmd_volume("adjust_volume",10,"preference",true),1320);
    CHECK(out.success && !std::strcmp(out.code,"unchanged") && out.percent==100 && state.revision==max_rev);

    // mute keeps resume, repeated mute does not overwrite
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_mute","request_id":"c_2","turn_id":1,"params":{"enabled":true},"persist":false,"scope":"boot","ttl_ms":1200})"),1400);
    CHECK(out.success && out.muted && out.volume==0 && out.percent==0 && out.resume_percent==100);
    CHECK(state.resume_raw==80);
    out=control_execute(state,cmd_volume("set_volume",40,"preference",true),1500);
    CHECK(out.success && out.muted && out.volume==0 && out.percent==0 && out.resume_percent==40);
    CHECK(state.resume_raw==32);
    const uint32_t mute_rev=state.revision;
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_mute","request_id":"c_3","turn_id":1,"params":{"enabled":true},"persist":false,"scope":"boot","ttl_ms":1200})"),1600);
    CHECK(out.success && !std::strcmp(out.code,"unchanged") && out.resume_percent==40 && state.revision==mute_rev);
    CHECK(state.resume_raw==32);
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_mute","request_id":"c_4","turn_id":1,"params":{"enabled":false},"persist":false,"scope":"boot","ttl_ms":1200})"),1700);
    CHECK(out.success && !out.muted && out.percent==40 && out.volume==32);
    // reset audio restores default 75%, keeps not muted
    out=control_execute(state,parse(R"({"type":"agent.command","action":"reset_audio","request_id":"c_5","turn_id":1,"params":{},"persist":false,"scope":"boot","ttl_ms":1200})"),1800);
    CHECK(out.success && out.percent==75 && out.volume==60 && !out.muted);

    // invalid params from parse are rejected without mutation
    auto bad=parse(R"({"type":"agent.command","action":"set_volume","request_id":"c_x","turn_id":1,"params":{"percent":101},"persist":true,"scope":"preference"})");
    CHECK(!bad.valid);
    const uint32_t before_bad=state.revision;
    out=control_execute(state,bad,1900);
    CHECK(!out.success && !std::strcmp(out.code,"invalid_params") && state.revision==before_bad);
    // unknown action is a business failure, not a protocol fault
    auto unknown=parse(R"({"type":"agent.command","action":"set_audio_fx","request_id":"c_y","turn_id":1,"params":{},"persist":false,"scope":"boot"})");
    CHECK(!unknown.valid && !std::strcmp(unknown.error_code,"unsupported"));
    // duplicate key/float/bool/string rejected
    auto float_cmd=parse(R"({"type":"agent.command","action":"set_volume","request_id":"c_z","turn_id":1,"params":{"percent":50.5},"persist":true,"scope":"preference"})");
    CHECK(!float_cmd.valid);
    auto bool_cmd=parse(R"({"type":"agent.command","action":"set_mute","request_id":"c_z","turn_id":1,"params":{"enabled":1},"persist":false,"scope":"boot"})");
    CHECK(!bool_cmd.valid);
    auto extra=parse(R"({"type":"agent.command","action":"reset_audio","request_id":"c_z","turn_id":1,"params":{"x":1},"persist":false,"scope":"boot"})");
    CHECK(!extra.valid);
    auto duplicate=parse(R"({"type":"agent.command","action":"set_volume","request_id":"c_z","turn_id":1,"params":{"percent":20,"percent":30},"persist":true,"scope":"preference"})");
    CHECK(!duplicate.valid);

    // display
    out=control_execute(state,cmd_volume("set_brightness",30,"preference",true),2000);
    CHECK(out.success && out.brightness==30 && out.on && out.has_screen);
    CHECK(control_effective_brightness(state)==30);
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_display_policy","request_id":"c_p1","turn_id":1,"params":{"dim_s":30},"persist":true,"scope":"preference"})"),2100);
    CHECK(out.success && out.dim_s==30 && out.off_s==0);
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_display_policy","request_id":"c_p2","turn_id":1,"params":{"off_s":60},"persist":true,"scope":"preference"})"),2200);
    CHECK(out.success && out.dim_s==30 && out.off_s==60);
    auto bad_combo=parse(R"({"type":"agent.command","action":"set_display_policy","request_id":"c_p3","turn_id":1,"params":{"dim_s":90},"persist":true,"scope":"preference"})");
    CHECK(bad_combo.valid);
    out=control_execute(state,bad_combo,2300);
    CHECK(!out.success && !std::strcmp(out.code,"invalid_params") && state.prefs.dim_s==30);
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_screen","request_id":"c_s1","turn_id":1,"params":{"on":false},"persist":false,"scope":"boot"})"),2400);
    CHECK(out.success && !out.on);
    out=control_execute(state,cmd_volume("set_brightness",40,"preference",true),2500);
    CHECK(out.success && out.brightness==40 && !out.on); // off stays off, recovery brightness changed
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_captions","request_id":"c_c1","turn_id":1,"params":{"enabled":false},"persist":true,"scope":"preference"})"),2600);
    CHECK(out.success && !out.enabled && !control_effective_captions(state));
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_screen","request_id":"c_s2","turn_id":1,"params":{"on":true},"persist":false,"scope":"boot"})"),2700);
    CHECK(out.success && out.on);

    // scenes
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_scene","request_id":"c_sc1","turn_id":1,"params":{"name":"night"},"persist":false,"scope":"boot"})"),3000);
    CHECK(out.success && !std::strcmp(out.code,"ok") && state.scene==ControlScene::Night);
    CHECK(control_effective_volume_percent(state)==25);
    CHECK(control_effective_brightness(state)==20);
    CHECK(control_effective_dim_s(state)==15 && control_effective_off_s(state)==60);
    out=control_execute(state,cmd_volume("adjust_volume",-10,"scene",false),3100);
    CHECK(out.success && out.percent==15 && state.scene_volume);
    // direct set_volume preference inside scene updates daily but actual stays capped
    out=control_execute(state,cmd_volume("set_volume",50,"preference",true),3200);
    CHECK(out.success && out.percent==15 && state.prefs.volume_raw==40);
    // switching to eco rebuilds from daily value, not from night's 15%
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_scene","request_id":"c_sc2","turn_id":1,"params":{"name":"eco"},"persist":false,"scope":"boot"})"),3300);
    CHECK(out.success && control_effective_volume_percent(state)==50);
    CHECK(control_effective_brightness(state)==40);
    CHECK(control_effective_dim_s(state)==15 && control_effective_off_s(state)==60);
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_scene","request_id":"c_sc3","turn_id":1,"params":{"name":"normal"},"persist":false,"scope":"boot"})"),3400);
    CHECK(out.success && control_effective_dim_s(state)==30 && control_effective_off_s(state)==60);
    CHECK(control_effective_brightness(state)==40);

    // session override cleared on disconnect
    out=control_execute(state,cmd_volume("adjust_volume",-10,"session",false),3500);
    CHECK(out.success && out.percent==40);
    control_reset_session(state,3600);
    CHECK(control_effective_volume_percent(state)==50);

    // sleep scene + show_page schedules
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_scene","request_id":"c_sl","turn_id":1,"params":{"name":"sleep"},"persist":false,"scope":"boot"})"),3700);
    CHECK(out.success && !std::strcmp(out.code,"scheduled") && out.scene_scheduled);
    control_wake(state,3800);
    CHECK(state.scene==ControlScene::Normal);
    out=control_execute(state,parse(R"({"type":"agent.command","action":"show_page","request_id":"c_pg","turn_id":1,"params":{"page":"device"},"persist":false,"scope":"boot"})"),3900);
    CHECK(out.success && !std::strcmp(out.code,"scheduled") && out.page==ControlPage::Device);

    // save preferences revision checks and commit
    const uint32_t rev_now=state.revision;
    out=control_execute(state,parse(R"({"type":"agent.command","action":"save_preferences","request_id":"c_sv","turn_id":1,"params":{"section":"audio"},"persist":false,"scope":"boot","if_revision":1})"),4000);
    CHECK(!out.success && !std::strcmp(out.code,"revision_conflict"));
    char save_json[320];
    std::snprintf(save_json,sizeof(save_json),
        R"({"type":"agent.command","action":"save_preferences","request_id":"c_sv","turn_id":1,"params":{"section":"audio"},"persist":false,"scope":"boot","if_revision":%u})",
        unsigned(rev_now));
    out=control_execute(state,parse(save_json,4000),4000);
    CHECK(out.success && out.needs_save && !std::strcmp(out.persistence,"pending"));
    control_commit_save(state,ControlSection::Audio,true,4100);
    CHECK(!state.dirty && state.saved.volume_raw==state.prefs.volume_raw);
    const auto json=control_format_result(parse(save_json,4000),out,5);
    CHECK(json.find("\"type\":\"device.command.result\"")!=std::string::npos);
    CHECK(json.find("\"section\":\"audio\"")!=std::string::npos);
    CHECK(json.find("\"revision\":")!=std::string::npos);
    CHECK(control_json_fits(json));
    // The emitted JSON must actually parse (this caught a missing closing quote
    // after request_id that made every result arrive as invalid JSON).
    {
        std::unique_ptr<cJSON,decltype(&cJSON_Delete)> parsed(
            cJSON_Parse(json.c_str()),cJSON_Delete);
        CHECK(parsed!=nullptr);
        const cJSON* rid=cJSON_GetObjectItemCaseSensitive(parsed.get(),"request_id");
        const cJSON* tid=cJSON_GetObjectItemCaseSensitive(parsed.get(),"turn_id");
        const cJSON* action=cJSON_GetObjectItemCaseSensitive(parsed.get(),"action");
        const cJSON* data=cJSON_GetObjectItemCaseSensitive(parsed.get(),"data");
        CHECK(cJSON_IsString(rid) && std::string(rid->valuestring)=="c_sv");
        CHECK(cJSON_IsNumber(tid) && tid->valueint==1);
        CHECK(cJSON_IsString(action) && std::string(action->valuestring)=="save_preferences");
        CHECK(cJSON_IsObject(data));
    }
    // Same roundtrip check for a volume result with the audio fields.
    {
        const auto vjson=control_format_result(
            parse(R"({"type":"agent.command","action":"set_volume","request_id":"c_v","turn_id":9,"params":{"percent":50},"persist":true,"scope":"preference"})"),
            out,7);
        std::unique_ptr<cJSON,decltype(&cJSON_Delete)> parsed(
            cJSON_Parse(vjson.c_str()),cJSON_Delete);
        CHECK(parsed!=nullptr);
        const cJSON* rid=cJSON_GetObjectItemCaseSensitive(parsed.get(),"request_id");
        CHECK(cJSON_IsString(rid) && std::string(rid->valuestring)=="c_v");
    }

    // dedup: same id same params replays, different params conflicts
    ControlDedupLog log{};
    auto c1=cmd_volume("adjust_volume",10,"preference",true);
    auto c2=c1;
    control_dedup_record(log,c1,out,5000);
    ControlOutcome replay{};
    CHECK(control_dedup_lookup(log,c1,5100,replay)==ControlDedupResult::Replay);
    c2.value=20;
    CHECK(control_dedup_lookup(log,c2,5100,replay)==ControlDedupResult::Conflict);
    CHECK(control_dedup_lookup(log,c1,40000,replay)==ControlDedupResult::None);
    control_dedup_clear(log);
    CHECK(control_dedup_lookup(log,c1,5100,replay)==ControlDedupResult::None);

    // hello advertises runtime revision/mute and optional P1 features
    const auto hello=control_format_hello(state);
    CHECK(hello.find("\"control_v1\"")!=std::string::npos);
    CHECK(hello.find("\"firmware_version\"")==std::string::npos);
    CHECK(hello.find("\"features\":[\"audio\",\"display\",\"status\",\"scene_basic\"]")!=std::string::npos);
    const auto hello_version=control_format_hello(state,0,"0.3.2");
    CHECK(hello_version.find("\"firmware_version\":\"0.3.2\"")!=std::string::npos);
    const auto hello_escaped=control_format_hello(state,0,"0.3\"2");
    CHECK(hello_escaped.find("\"firmware_version\":\"0.3\\\"2\"")!=std::string::npos);
    const auto hello_p1=control_format_hello(state,kControlFeatureLed|kControlFeatureWeatherPage|kControlFeatureCalendarPage);
    CHECK(hello_p1.find("\"led\",\"weather_page\",\"calendar_page\"")!=std::string::npos);
    const auto hello_battery=control_format_hello(state,kControlFeatureBattery);
    CHECK(hello_battery.find("\"battery\"")!=std::string::npos);

    // Battery status query parses and formats like the other status sections;
    // the hardware reading itself is filled in voice.cpp / xmini battery ADC.
    auto battery_cmd=parse(R"({"type":"agent.command","action":"get_status","request_id":"c_bat","turn_id":1,"params":{"section":"battery"},"persist":false,"scope":"boot"})");
    CHECK(battery_cmd.valid && battery_cmd.action==ControlAction::GetStatus &&
          battery_cmd.section==ControlSection::Battery);
    out=control_execute(state,battery_cmd,5000);
    CHECK(out.success && out.has_section && out.section==ControlSection::Battery &&
          out.revision==state.revision);
    out.has_battery=true;
    out.battery_percent=85;
    const auto battery_json=control_format_result(battery_cmd,out,9);
    CHECK(battery_json.find("\"section\":\"battery\"")!=std::string::npos);
    CHECK(battery_json.find("\"percent\":85")!=std::string::npos);
    CHECK(control_json_fits(battery_json));

    // Study / story scenes and LED state
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_scene","request_id":"c_study","turn_id":1,"params":{"name":"study"},"persist":false,"scope":"boot"})"),6000);
    CHECK(out.success && state.scene==ControlScene::Study);
    CHECK(control_effective_volume_percent(state)==40);
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_scene","request_id":"c_story","turn_id":1,"params":{"name":"story"},"persist":false,"scope":"boot"})"),6100);
    CHECK(out.success && state.scene==ControlScene::Story);
    CHECK(control_effective_volume_percent(state)==35);
    CHECK(control_effective_brightness(state)==20);
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_scene","request_id":"c_norm2","turn_id":1,"params":{"name":"normal"},"persist":false,"scope":"boot"})"),6200);
    CHECK(out.success && state.scene==ControlScene::Normal);

    auto led_cmd=parse(R"({"type":"agent.command","action":"set_led","request_id":"c_led1","turn_id":1,"params":{"mode":"solid"},"persist":false,"scope":"boot"})");
    CHECK(led_cmd.valid && led_cmd.action==ControlAction::SetLed && led_cmd.has_led_mode);
    out=control_execute(state,led_cmd,6300);
    CHECK(out.success && out.has_led && out.led_on && out.led_mode==ControlLedMode::Solid && out.led_brightness==50);
    const uint32_t led_rev=state.revision;
    out=control_execute(state,led_cmd,6310);
    CHECK(out.success && !std::strcmp(out.code,"unchanged") && state.revision==led_rev);
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_led","request_id":"c_led2","turn_id":1,"params":{"color":"blue"},"persist":false,"scope":"boot"})"),6400);
    CHECK(out.success && state.led_color==ControlLedColor::Blue && out.led_on);
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_led","request_id":"c_led3","turn_id":1,"params":{"delta":10},"persist":false,"scope":"boot"})"),6500);
    CHECK(out.success && out.led_brightness==60);
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_led","request_id":"c_led4","turn_id":1,"params":{"brightness":30},"persist":false,"scope":"boot"})"),6600);
    CHECK(out.success && out.led_brightness==30 && state.led_brightness==30);
    out=control_execute(state,parse(R"({"type":"agent.command","action":"set_led","request_id":"c_led5","turn_id":1,"params":{"mode":"breath"},"persist":false,"scope":"boot"})"),6700);
    CHECK(out.success && state.led_mode==ControlLedMode::Breath);
    // Invalid combinations and unknown colors fail without mutation
    auto bad_led=parse(R"({"type":"agent.command","action":"set_led","request_id":"c_led6","turn_id":1,"params":{"brightness":20,"delta":5},"persist":false,"scope":"boot"})");
    CHECK(!bad_led.valid);
    auto bad_color=parse(R"({"type":"agent.command","action":"set_led","request_id":"c_led7","turn_id":1,"params":{"color":"chartreuse"},"persist":false,"scope":"boot"})");
    CHECK(!bad_color.valid);
    // LED rendering: blocked in quiet/night/study, rainbow/breath/status work
    ControlState led_state{};
    led_state.led_mode=ControlLedMode::Solid;
    led_state.led_color=ControlLedColor::Blue;
    led_state.led_brightness=100;
    auto rgb=control_led_output(led_state,0,0);
    CHECK(rgb.r==0 && rgb.b>0 && rgb.g>0);
    led_state.led_mode=ControlLedMode::Rainbow;
    auto rgb1=control_led_output(led_state,0,0);
    auto rgb2=control_led_output(led_state,1000,0);
    CHECK((rgb1.r!=rgb2.r || rgb1.g!=rgb2.g || rgb1.b!=rgb2.b));
    led_state.led_mode=ControlLedMode::Status;
    auto st_idle=control_led_output(led_state,0,0);
    auto st_listen=control_led_output(led_state,0,1);
    auto st_fault=control_led_output(led_state,0,4);
    CHECK(st_idle.r==0&&st_idle.g==0&&st_idle.b==0);
    CHECK(st_listen.b>st_listen.r);
    CHECK(st_fault.r>st_fault.g && st_fault.r>st_fault.b);
    led_state.led_mode=ControlLedMode::Solid;
    led_state.scene=ControlScene::Night;
    auto blocked=control_led_output(led_state,0,0);
    CHECK(blocked.r==0&&blocked.g==0&&blocked.b==0);
    led_state.scene=ControlScene::Normal;

    // Page payload parsing for weather/calendar
    auto weather=parse(R"({"type":"agent.command","action":"show_page","request_id":"c_w","turn_id":1,"params":{"page":"weather","city":"西安","temp":12,"text":"晴","updated":"14:30"},"persist":false,"scope":"boot"})");
    CHECK(weather.valid && weather.page==ControlPage::Weather && weather.page_temp==12 && weather.has_page_temp);
    CHECK(std::string(weather.page_city)=="西安" && std::string(weather.page_text)=="晴");
    auto bad_weather=parse(R"({"type":"agent.command","action":"show_page","request_id":"c_w2","turn_id":1,"params":{"page":"weather","temp":99},"persist":false,"scope":"boot"})");
    CHECK(!bad_weather.valid);
    auto calendar=parse(R"({"type":"agent.command","action":"show_page","request_id":"c_cal","turn_id":1,"params":{"page":"calendar","lunar":"农历丙午年冬月初一"},"persist":false,"scope":"boot"})");
    CHECK(calendar.valid && calendar.page==ControlPage::Calendar && std::string(calendar.page_lunar)=="农历丙午年冬月初一");
    auto bad_calendar=parse(R"({"type":"agent.command","action":"show_page","request_id":"c_cal2","turn_id":1,"params":{"page":"calendar","unknown":1},"persist":false,"scope":"boot"})");
    CHECK(!bad_calendar.valid);
    auto study_cmd=parse(R"({"type":"agent.command","action":"set_scene","request_id":"c_sc9","turn_id":1,"params":{"name":"study"},"persist":false,"scope":"boot"})");
    CHECK(study_cmd.valid && study_cmd.scene==ControlScene::Study);
}

static void session_test() {
    Session s;
    s.start(0);
    session_event(s,R"({"type":"hello_response","code":200,"capabilities":["turn_v1","control_v1"]})",1);
    CHECK(s.control_capable() && s.listening());
    session_event(s,R"({"type":"request_text","text":"音量调到五十","turn_id":12})",10);
    CHECK(s.phase()==Phase::Thinking);
    session_event(s,R"({"type":"agent.command","action":"set_volume","request_id":"c_abc123","turn_id":12,"params":{"percent":50},"persist":true,"scope":"preference","ttl_ms":1200})",20);
    CHECK(s.phase()==Phase::Thinking); // must not end session
    ControlCommand cmd{};
    CHECK(s.take_command(cmd));
    CHECK(cmd.valid && cmd.action==ControlAction::SetVolume && cmd.value==50 && cmd.turn_id==12);
    CHECK(std::string(cmd.request_id)=="c_abc123");
    CHECK(!s.take_command(cmd));

    // control.complete next=listen clears thinking and shows notice, repeat is harmless
    session_event(s,R"({"type":"control.complete","turn_id":12,"request_id":"c_abc123","notice":"已静音","next":"listen"})",30);
    CHECK(s.listening() && s.notice()=="已静音");
    session_event(s,R"({"type":"control.complete","turn_id":12,"request_id":"c_abc123","notice":"已静音","next":"listen"})",40);
    CHECK(s.listening());

    // show_page scheduled then home commits page and closes
    session_event(s,R"({"type":"request_text","text":"显示设备信息","turn_id":13})",50);
    session_event(s,R"({"type":"agent.command","action":"show_page","request_id":"c_page","turn_id":13,"params":{"page":"device"},"persist":false,"scope":"boot"})",60);
    CHECK(s.take_command(cmd) && cmd.page==ControlPage::Device);
    session_event(s,R"({"type":"control.complete","turn_id":13,"request_id":"c_page","notice":"已显示设备信息","next":"home"})",70);
    CHECK(s.phase()==Phase::Closed);
    HomeEvent ev{};
    CHECK(s.take_home_event(ev) && ev.action==ControlAction::ShowPage && ev.page==ControlPage::Device);

    // sleep scene home event
    s.start(100);
    session_event(s,R"({"type":"hello_response","code":200,"capabilities":["turn_v1","control_v1"]})",101);
    session_event(s,R"({"type":"request_text","text":"我要睡觉了","turn_id":21})",110);
    session_event(s,R"({"type":"agent.command","action":"set_scene","request_id":"c_sleep","turn_id":21,"params":{"name":"sleep"},"persist":false,"scope":"boot"})",120);
    CHECK(s.take_command(cmd) && cmd.action==ControlAction::SetScene && cmd.scene==ControlScene::Sleep);
    session_event(s,R"({"type":"control.complete","turn_id":21,"request_id":"c_sleep","notice":"晚安","next":"home"})",130);
    CHECK(s.phase()==Phase::Closed && s.take_home_event(ev) && ev.action==ControlAction::SetScene && ev.scene==ControlScene::Sleep);

    // stale turn / wrong phase produce failure command, no protocol fault
    s.start(200);
    session_event(s,R"({"type":"hello_response","code":200,"capabilities":["turn_v1","control_v1"]})",201);
    session_event(s,R"({"type":"request_text","text":"音量","turn_id":30})",210);
    session_event(s,R"({"type":"agent.command","action":"set_volume","request_id":"c_old","turn_id":29,"params":{"percent":50},"persist":true,"scope":"preference"})",220);
    CHECK(s.phase()==Phase::Thinking && s.take_command(cmd) && !cmd.valid);
    CHECK(std::string(cmd.error_code)=="stale_turn");
    session_event(s,R"({"type":"agent.command","action":"set_volume","request_id":"c_bad","turn_id":30,"params":{"percent":101},"persist":true,"scope":"preference"})",230);
    CHECK(s.phase()==Phase::Thinking && s.take_command(cmd) && !cmd.valid);
    CHECK(std::string(cmd.error_code)=="invalid_params");

    // legacy commands still work with old firmware (no control_v1)
    s.start(300);
    session_event(s,R"({"type":"hello_response","code":200})",301);
    CHECK(!s.control_capable());
    session_event(s,R"({"type":"agent.command","action":"show_weather"})",310);
    CHECK(s.phase()==Phase::Closed && s.show_weather());
    s.start(400);
    session_event(s,R"({"type":"hello_response","code":200,"capabilities":["turn_v1","control_v1"]})",401);
    session_event(s,R"({"type":"agent.command","action":"show_weather"})",410);
    CHECK(s.phase()==Phase::Closed && s.show_weather());

    // hello without control_v1 ignores new event gracefully
    s.start(500);
    session_event(s,R"({"type":"hello_response","code":200,"capabilities":["turn_v1"]})",501);
    CHECK(!s.control_capable());

    // Weather / calendar page payload survives until control.complete(home).
    s.start(600);
    session_event(s,R"({"type":"hello_response","code":200,"capabilities":["turn_v1","control_v1"]})",601);
    session_event(s,R"({"type":"request_text","text":"显示西安天气","turn_id":41})",610);
    session_event(s,R"({"type":"agent.command","action":"show_page","request_id":"c_w","turn_id":41,"params":{"page":"weather","city":"西安","temp":12,"text":"晴","updated":"14:30"},"persist":false,"scope":"boot"})",620);
    CHECK(s.take_command(cmd) && cmd.page==ControlPage::Weather && cmd.page_temp==12);
    session_event(s,R"({"type":"control.complete","turn_id":41,"request_id":"c_w","notice":"已显示天气","next":"home"})",630);
    HomeEvent wev{};
    CHECK(s.phase()==Phase::Closed && s.take_home_event(wev));
    CHECK(wev.action==ControlAction::ShowPage && wev.page==ControlPage::Weather);
    CHECK(std::string(wev.city)=="西安" && std::string(wev.text)=="晴" &&
          std::string(wev.updated)=="14:30" && wev.has_temperature && wev.temperature==12);
    s.start(700);
    session_event(s,R"({"type":"hello_response","code":200,"capabilities":["turn_v1","control_v1"]})",701);
    session_event(s,R"({"type":"request_text","text":"显示今天日期","turn_id":42})",710);
    session_event(s,R"({"type":"agent.command","action":"show_page","request_id":"c_cal","turn_id":42,"params":{"page":"calendar","lunar":"农历丙午年冬月初一"},"persist":false,"scope":"boot"})",720);
    CHECK(s.take_command(cmd) && cmd.page==ControlPage::Calendar);
    session_event(s,R"({"type":"control.complete","turn_id":42,"request_id":"c_cal","next":"home"})",730);
    HomeEvent cev{};
    CHECK(s.take_home_event(cev) && cev.page==ControlPage::Calendar &&
          std::string(cev.lunar)=="农历丙午年冬月初一");
}

int main() {
    engine_test();
    session_test();
    std::puts("PASS control engine: volume/mute/display/scenes/led/pages/preferences/dedup/format and session protocol");
}
