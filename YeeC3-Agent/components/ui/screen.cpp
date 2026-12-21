#include "screen.hpp"
#include "ascii.hpp"
#include "text_page.hpp"
#include <algorithm>
#include <cstdio>
#include <cstring>
#include <string>

namespace yee::ui {
#if __has_include("generated/font.inc") && !defined(YEE_NO_FONT)
struct Glyph { uint16_t code; uint8_t bytes[32]; };
#include "generated/font.inc"
static constexpr bool chinese=true;
#else
static constexpr bool chinese=false;
#endif
bool has_font() { return chinese; }
View choose_view(const Diagnostics& d,bool online,bool device) {
    if (d.pending) return d.error==Failure::None?View::Connect:View::Retry;
    if (d.service.result==Check::Running) return View::Check;
    switch (d.phase) {
        case Phase::Hello: return View::Connect;
        case Phase::Greeting: return View::Greeting;
        case Phase::Listen: return View::Listen;
        case Phase::Thinking: return View::Think;
        case Phase::Recognize: return View::Think;
        case Phase::Cancel: return View::Think;
        case Phase::Buffer: case Phase::Play: case Phase::Drain: case Phase::Tail: return View::Answer;
        default: break;
    }
    if (device && online) return View::Device;
    if (!online) return View::Error;
    if (!d.service.usable() || d.error==Failure::Connect || d.error==Failure::Lost)
        return View::AgentSetup;
    if (!d.ready || d.error!=Failure::None || d.phase==Phase::Fault) return View::Error;
    return View::Clock;
}
uint8_t input_level(const Pcm& frame) {
    int peak=0;
    for (int sample:frame) peak=std::max(peak,sample<0?-sample:sample);
    constexpr int steps[]={100,165,260,420,680,1100,1800,2900,4700,7600,12300,20000};
    return uint8_t(std::upper_bound(std::begin(steps),std::end(steps),peak)-std::begin(steps));
}

namespace {
struct Canvas {
    Frame& buf;
    void dot(int x,int y,bool on=true) {
        if (unsigned(x)>=128 || unsigned(y)>=64) return;
        auto& col=buf[128*(y/8)+x];
        if (on) col|=uint8_t(1u<<(y&7));
        else col&=uint8_t(~(1u<<(y&7)));
    }
    void rect(int x,int y,int w,int h,bool on=true) {
        for (int i=0;i<w;++i)
            for (int j=0;j<h;++j) dot(x+i,y+j,on);
    }
    void pill(int x,int y,int w,int h,bool on=true) {
        rect(x+2,y,w-4,h,on);
        rect(x+1,y+1,w-2,h-2,on);
        rect(x,y+2,w,h-4,on);
    }
    void ascii(int x,int y,std::string_view text,int stride=6,bool ink=true) {
        for (char ch:text) {
            if (ch>='a' && ch<='z') ch=char(ch-32);
            const char* at=ch?std::strchr(chars,ch):nullptr;
            const auto& g=glyphs[at?at-chars:sizeof(chars)-2];
            const int scale=stride>=8?2:1;
            int dx=x;
            for (int col=0;col<5;++col) {
                const int w=(stride==10 && col==2) || (stride==8 && col>0 && col<4)?1:scale;
                for (int b=0;b<7;++b)
                    if (g[col]&(1<<b)) rect(dx,y+b*scale,w,scale,ink);
                dx+=w;
            }
            x+=stride;
        }
    }
    void centered(int y,std::string_view text,int stride=6) {
        ascii((129-int(text.size())*stride)/2,y,text,stride);
    }
    // Render lowercase Latin (for example the "admin" account name) with the
    // CJK font.  The 5x7 ASCII fallback only contains uppercase glyphs.
    void lower_centered(int y,std::string_view text) {
        if (!chinese) {
            centered(y,text,12);
            return;
        }
        int x=(128-int(text.size())*8)/2;
        while (!text.empty()) {
            glyph(x,y,next_glyph(text));
            x+=8;
        }
    }
    // Draw one UTF-8 row (ASCII 8 px, CJK 16 px), optionally centred and
    // clipped to the 128 px display width.
    void utf8_row(int y,std::string_view text,bool center=true,int max_width=124) {
        if (text.empty()) return;
        int total=0;
        for (auto rest=text;!rest.empty();) {
            auto cp=next_glyph(rest);
            total+=cp<128?8:16;
            if (total>=max_width) break;
        }
        int x=center?(128-total)/2:2;
        if (x<0) x=0;
        for (auto rest=text;!rest.empty() && x<126;) {
            auto cp=next_glyph(rest);
            const int width=cp<128?8:16;
            if (x+width>127) break;
            glyph(x,y,cp);
            x+=width;
        }
    }
    void glyph(int x,int y,uint16_t cp) {
#if __has_include("generated/font.inc") && !defined(YEE_NO_FONT)
        // The font generator centres each glyph. Restore baseline punctuation.
        if (cp==0x3002) {
            rect(x+3,y+11,2,1);rect(x+3,y+14,2,1);
            rect(x+2,y+12,1,2);rect(x+5,y+12,1,2);return;
        }
        if (cp==0xff0c || cp==0x3001) {
            rect(x+3,y+11,2,2);
            dot(x+(cp==0xff0c?3:4),y+13);dot(x+(cp==0xff0c?2:5),y+14);return;
        }
        auto it=std::lower_bound(std::begin(font_table),std::end(font_table),cp,
            [](const Glyph& glyph,uint16_t key){return glyph.code<key;});
        if (it!=std::end(font_table) && it->code==cp) {
            // The generated ASCII glyphs are centred in 16 pixels. Fit them into 8.
            int left=0,right=15;
            if (cp<128) {
                while (left<15 && !(it->bytes[left]|it->bytes[16+left])) ++left;
                while (right>left && !(it->bytes[right]|it->bytes[16+right])) --right;
            }
            int width=right-left+1;
            for (int i=left;i<=right;++i) {
                const int dx=cp<128 ? (width>7?(i-left)*7/width:(8-width)/2+i-left) : i;
                for (int j=0;j<16;++j)
                    if (it->bytes[i+16*(j/8)]&(1<<(j&7))) dot(x+dx,y+j);
            }
            return;
        }
#else
        (void)cp;
#endif
        ascii(x+4,y+4,"?");
    }
    void label(int center,int y,std::string_view zh,std::string_view en) {
        if (!chinese) { ascii(center-int(en.size())*3,y+4,en); return; }
        int x=center-int(zh.size()/3)*8; // fixed labels contain only Chinese
        while (!zh.empty()) { glyph(x,y,next_glyph(zh)); x+=16; }
    }
    void wifi(int x,int y,int rssi) {
        const int bars=rssi==0?0:rssi>=-55?4:rssi>=-67?3:rssi>=-78?2:1;
        for (int i=0;i<4;++i) {
            const int h=i<bars?3+i*3:1;
            rect(x+i*4,y+12-h,3,h);
        }
    }
    void speaker(int x,int y,bool mute) {
        rect(x,y+4,3,5);
        for (int i=0;i<4;++i) rect(x+3+i,y+3-i,1,7+2*i);
        if (mute) {
            for(int i=0;i<5;++i) {dot(x+9+i,y+4+i);dot(x+9+i,y+8-i);}
        } else {
            rect(x+9,y+4,1,5); rect(x+12,y+3,1,7);
            for (int i=0;i<2;++i) {dot(x+8,y+3+6*i);dot(x+11,y+2+8*i);}
        }
    }
    void mic(int x,int y) {
        pill(x+3,y,5,9);
        for (int v:{0,10}) rect(x+v,y+5,1,5);
        rect(x+1,y+10,2,1); rect(x+8,y+10,2,1);
        rect(x+3,y+11,5,1); rect(x+5,y+12,1,2); rect(x+2,y+14,7,1);
    }
    void buddy(int x,int y,uint32_t now,bool happy=false) {
        // 32 x 30 pixel desktop companion.
        pill(x+14,y,5,4); rect(x+16,y+4,1,3);
        pill(x+2,y+6,28,22); pill(x+4,y+8,24,17,false);
        rect(x,y+13,2,9); rect(x+30,y+13,2,9);
        for (int i:{9,20}) {
            if (happy) { rect(x+i,y+13,4,2);dot(x+i-1,y+15);dot(x+i+4,y+15); }
            else if (now%4200<200) rect(x+i,y+15,4,2);
            else pill(x+i,y+12,4,6);
        }
        rect(x+14,y+21,4,1); dot(x+13,y+20);dot(x+18,y+20);
        rect(x+8,y+28,5,2); rect(x+19,y+28,5,2);
    }
    // Hand-set strokes in a 20 x 30 cell. Each vertex is a stroke centre.
    void digit(int x,int y,int digit) {
        using Point=std::pair<int,int>;
        auto stroke=[&](std::initializer_list<Point> path) {
            auto a=*path.begin();
            for (auto b:path) {
                int dx=b.first-a.first,dy=b.second-a.second;
                int n=std::max({1,dx<0?-dx:dx,dy<0?-dy:dy});
                for(int i=0;i<=n;++i) {
                    int px=x+a.first+(dx*i+(dx<0?-n:n)/2)/n;
                    int py=y+a.second+(dy*i+(dy<0?-n:n)/2)/n;
                    rect(px-1,py-2,3,5);rect(px-2,py-1,5,3);
                }
                a=b;
            }
        };
        auto loop=[&](int top,int bottom){
            stroke({{7,top},{12,top},{15,top+1},{17,top+4},{17,bottom-4},{15,bottom-1},
                    {12,bottom},{7,bottom},{4,bottom-1},{2,bottom-4},{2,top+4},{4,top+1},{7,top}});
        };
        switch(digit) {
            case 0: loop(2,27); break;
            case 1: stroke({{5,7},{11,2},{11,27}});break;
            case 2: stroke({{2,7},{3,4},{6,2},{13,2},{16,4},{17,7},{17,10},{15,13},{4,22},{2,25},{2,27},{17,27}});break;
            case 3: stroke({{2,5},{5,2},{13,2},{16,4},{17,7},{16,11},{13,14},{8,14}});
                    stroke({{13,14},{16,16},{17,19},{17,22},{15,25},{12,27},{6,27},{2,24}});break;
            case 4: stroke({{14,27},{14,2},{12,2},{2,18},{2,19},{17,19}});break;
            case 5: stroke({{16,2},{4,2},{3,14},{7,12},{13,12},{16,14},{17,17},{17,22},{15,25},{12,27},{6,27},{2,24}});break;
            case 6: loop(13,27);stroke({{2,18},{2,9},{3,6},{6,3},{9,2},{15,2}});break;
            case 7: stroke({{2,2},{17,2},{17,4},{6,27}});break;
            case 8: loop(2,14);loop(14,27);break;
            case 9: loop(2,16);stroke({{17,12},{17,20},{16,23},{13,26},{10,27},{4,27}});break;
            default: rect(x+1,y+13,18,4);
        }
    }
    void clock(const Screen& s) {
        wifi(2,2,s.rssi);
        speaker(112,1,!s.volume);
        if (s.month) {
            const char* days[]={"周日","周一","周二","周三","周四","周五","周六"};
            const char* week[]={"SUN","MON","TUE","WED","THU","FRI","SAT"};
            char date[12];
            std::snprintf(date,sizeof(date),"%02u/%02u",unsigned(s.month),unsigned(s.day));
            ascii(27,4,date,7);
            rect(65,6,2,2);
            label(87,0,days[s.weekday%7],week[s.weekday%7]);
        } else label(64,0,"正在校时","SYNC TIME");
        digit(12,17,s.month?s.hour/10:-1); digit(36,17,s.month?s.hour%10:-1);
        digit(72,17,s.month?s.minute/10:-1); digit(96,17,s.month?s.minute%10:-1);
        if (!s.month || (s.now/1000)%2==0 || s.dim) {
            pill(61,24,6,5);pill(61,35,6,5);
        }
        rect(4,56,17,1); rect(107,56,17,1);
        label(64,48,"请按键说话","PRESS TO TALK");
    }
    void weather(const Screen& s) {
        wifi(2,2,s.rssi);
        speaker(112,1,!s.volume);
        if (s.weather_city.empty()) label(64,2,"天气","WEATHER");
        else utf8_row(2,s.weather_city);
        char temp[16]{};
        if (s.has_temperature)
            std::snprintf(temp,sizeof(temp),"%d C",int(s.temperature));
        else
            std::snprintf(temp,sizeof(temp),"-- C");
        centered(18,temp,10);
        if (!s.weather_text.empty()) utf8_row(38,s.weather_text);
        else label(64,38,"暂无数据","NO DATA");
        char update[24]{};
        if (!s.weather_updated.empty())
            std::snprintf(update,sizeof(update),"UPD %.*s",
                          int(s.weather_updated.size()),s.weather_updated.data());
        else
            std::snprintf(update,sizeof(update),"PRESS TO TALK");
        centered(53,update,6);
    }
    void calendar(const Screen& s) {
        wifi(2,2,s.rssi);
        speaker(112,1,!s.volume);
        if (s.year && s.month) {
            char date[20]{};
            std::snprintf(date,sizeof(date),"%04u-%02u-%02u",
                          unsigned(s.year),unsigned(s.month),unsigned(s.day));
            centered(6,date,7);
            const char* days[]={"周日","周一","周二","周三","周四","周五","周六"};
            const char* week[]={"SUN","MON","TUE","WED","THU","FRI","SAT"};
            label(64,10,days[s.weekday%7],week[s.weekday%7]);
            if (!s.lunar.empty()) utf8_row(28,s.lunar);
            else utf8_row(28,"农历信息暂缺");
        } else {
            label(64,16,"正在校时","SYNC TIME");
        }
        label(64,48,"短按说话","PRESS TO TALK");
    }
    void timer(int x,uint32_t ms) {
        char buf[12];
        std::snprintf(buf,sizeof(buf),"%02u:%02u",unsigned(ms/60000%100),unsigned(ms/1000%60));
        ascii(x,4,buf);
    }
    void listen(const Screen& s) {
        mic(2,0);
        label(49,0,s.mic_ready?"聆听中":"准备中",s.mic_ready?"LISTEN":"WAIT");
        timer(96,s.elapsed);
        buddy(5,17,s.now);
        if (!s.notice.empty() && s.notice_error) {
            // A failed turn leaves a readable prompt long enough to notice,
            // while the microphone is already usable again.
            label(83,17,"出错了","ERROR");
            label(64,48,s.mic_ready?"请再说一次":"准备中",s.mic_ready?"PLEASE REPEAT":"GET READY");
            return;
        }
        if (!s.notice.empty()) {
            // Silent control acknowledgement (mute, strong hint, bedtime...).
            // Keep it readable without pretending the turn failed.
            auto page=page_of(s.notice,0);
            const size_t rows=std::min<size_t>(2,page.lengths[0]? (page.lengths[1]?2:1):0);
            size_t offset=0;
            for (size_t row=0;row<rows;++row) {
                const bool single=page.pages==1 && page.lengths[1]==0;
                int x=single?64-int(page.widths[row])/2:0;
                for (size_t i=0;i<page.lengths[row];++i) {
                    const auto cp=page.cells[offset++];
                    glyph(x,row?32:20,cp);
                    x+=cp<128?8:16;
                }
            }
            label(64,48,s.mic_ready?"请继续说":"准备中",s.mic_ready?"SPEAK":"GET READY");
            return;
        }
        if (!s.mic_ready) {
            label(83,17,"准备中","GET READY");
            label(64,48,"短按结束","PRESS TO END");
            return;
        }
        label(83,17,s.repeat?"请重说":"请说",s.repeat?"REPEAT":"SPEAK");
        for(int i=0;i<12;++i) {
            int h=i<s.level?9:2;
            rect(48+6*i,40-h/2,4,h);
        }
        label(64,48,"短按结束","PRESS TO END");
    }
    void message(const Screen& s) {
        bool thinking=s.view==View::Think;
        if (thinking) mic(1,0); else speaker(1,1,!s.volume);
        if (thinking) label(43,0,"你说","YOU");
        else if (s.buffering) label(43,0,"缓冲","BUFFER");
        else label(43,0,"回答","REPLY");
        if (!chinese || s.caption.empty() || !s.captions) {
            timer(95,thinking?s.elapsed:s.played_ms);
            buddy(7,17,s.now,!thinking);
            const bool recognize=thinking && s.recognizing;
            if (!s.captions) centered(24,"CAPTIONS OFF",6);
            else label(84,24,recognize?"识别中":thinking?"思考中":"播报中",
                  recognize?"RECOGNIZING":thinking?"THINKING":"PLAYING");
            label(64,48,"短按打断","PRESS TO STOP");
            return;
        }
        size_t index=s.elapsed/4000;
        auto page=page_of(s.caption,index);
        if (page.pages && index>=page.pages) {
            index%=page.pages;
            page=page_of(s.caption,index);
        }
        if (page.pages>1) {
            char counter[24];
            std::snprintf(counter,sizeof(counter),"%u/%u",unsigned(index+1),unsigned(page.pages));
            const int w=6*int(std::strlen(counter))+6;
            if (!thinking && !s.buffering && w<=30) timer(65,s.played_ms);
            pill(128-w,1,w,13);
            ascii(131-w,4,counter,6,false);
        } else timer(95,thinking?s.elapsed:s.played_ms);
        const bool single=page.count && !page.lengths[1];
        const bool brief=page.pages==1 && single && page.widths[0]<=80;
        if (brief) buddy(4,17,s.now,!thinking);
        size_t offset=0;
        for(int row=0;row<3;++row) {
            int x=single?(brief?84:64)-page.widths[row]/2:0;
            for (int i=0;i<page.lengths[row];++i) {
                auto cp=page.cells[offset++];
                glyph(x,single?24:16+16*row,cp);
                x+=cp<128?8:16;
            }
        }
        if (!page.lengths[2]) {
            const bool recognize=thinking && s.recognizing;
            label(64,48,recognize?"识别中":thinking?"正在思考":"短按打断",
                  recognize?"RECOGNIZING":thinking?"THINKING":"PRESS TO STOP");
        }
        if (thinking || s.buffering) {
            for(int i=0;i<3;++i) {
                int h=(s.now/400)%3==unsigned(i)?5:2;
                rect(63+i*5,8-h/2,3,h);
            }
        }
    }
    void setup(const Screen& s) {
        const bool first=s.view==View::Hotspot;
        const bool device=s.view==View::Device;
        if (device) wifi(2,1,s.rssi);
        else {
            // Hotspot indicator, independent of the home network signal.
            pill(7,6,4,4);rect(8,10,2,5);
            for (int dx:{-1,1}) {
                int x=dx<0?7:10;
                for (int d:{3,6}) {
                    rect(x+dx*d,6,1,4);
                    for (int j=1;j<=d/3;++j) {
                        dot(x+dx*(d-j),6-j);dot(x+dx*(d-j),9+j);
                    }
                }
            }
        }
        if (device) label(62,0,"设备管理","MANAGE");
        else label(58,0,first?"连接热点":"打开网址",first?"JOIN AP":"OPEN URL");
        if (!device) ascii(108,4,first?"1/2":"2/2");
        const auto text=s.primary;
        if (text.size()>12) centered(17,text,8);
        else centered(17,text,text.size()>10?10:12);
        if (device) {
            label(64,32,"管理账户","ACCOUNT");
            lower_centered(48,s.secondary);
        } else {
            label(64,32,first?"热点密码":"管理账户",first?"PASSWORD":"ACCOUNT");
            if (first) centered(49,s.secondary,s.secondary.size()>10?10:12);
            else lower_centered(48,s.secondary);
        }
    }
    void agent_setup(const Screen& s) {
        if (!s.configured) label(64,0,"服务未配置","SET UP AGENT");
        else if (s.check==Check::Auth) label(64,0,"令牌验证失败","CHECK TOKEN");
        else if (s.check==Check::Clock) label(64,0,"等待时间同步","SYNC TIME");
        else if (s.check==Check::Unconfigured) label(64,0,"服务配置不全","CHECK AI SETUP");
        else label(64,0,"服务连接失败","AGENT OFFLINE");
        label(64,16,"打开设备后台","OPEN WEB ADMIN");
        centered(35,s.primary,8);
        if (s.check==Check::Auth) label(64,48,"检查设备令牌","DEVICE TOKEN");
        else label(64,48,"检查服务地址","AGENT ADDRESS");
    }
    void error(const Screen& s) {
        pill(1,1,14,14);rect(7,3,2,6,false);rect(7,11,2,2,false);
        label(64,0,"需要检查","CHECK");
        switch (s.error) {
            case Failure::Offline: label(64,22,"网络已断开","OFFLINE");break;
            case Failure::Clock: label(64,22,"等待时间同步","SYNC TIME");break;
            case Failure::Connect: label(64,22,"服务连接失败","CHECK SERVER");break;
            case Failure::Lost: label(64,22,"连接已断开","LINK LOST");break;
            case Failure::Protocol: label(64,22,"协议异常","BAD PROTOCOL");break;
            case Failure::Timeout: label(64,22,"等待超时","TIMEOUT");break;
            case Failure::Overflow: label(64,22,"缓存已满","BUFFER FULL");break;
            case Failure::Lag: label(64,22,"上传过慢","UPLOAD LAG");break;
            case Failure::Setup: label(64,22,"服务未配置","SETUP NEEDED");break;
            default: label(64,22,"音频设备异常","CHECK AUDIO");break;
        }
        if (s.error==Failure::Offline) label(64,48,"长按配网","HOLD FOR SETUP");
        else if (s.error==Failure::Setup) label(64,48,"访问设备 IP 配置","OPEN WEB ADMIN");
        else if (s.error==Failure::Codec) label(64,48,"检查音频硬件","CHECK HARDWARE");
        else label(64,48,"短按重试","PRESS TO RETRY");
    }
    void status(const Screen& s) {
        buddy(4,17,s.now,s.view==View::Boot || s.view==View::Saved);
        const auto title=[&](const char* zh,const char* en){ label(84,24,zh,en); };
        const auto foot=[&](const char* zh,const char* en){ label(64,48,zh,en); };
        if (s.view==View::Boot) centered(3,"YEE  /  XMINI C3",7);
        else {
            wifi(2,2,s.rssi);
            centered(4,"YEE AI",7);
            for(unsigned i=0;i<3;++i) {
                int h=(s.now/400)%3==i?5:2;
                rect(111+int(i)*6,8-h/2,3,h);
            }
        }
        switch (s.view) {
            case View::Boot: title("你好","HELLO");foot("短按配网","PRESS FOR SETUP");break;
            case View::Join: title("正在连接网络","CONNECTING");foot("请稍候","PLEASE WAIT");break;
            case View::Trial: title("测试网络","TEST WI-FI");foot("正在获取地址","GETTING IP");break;
            case View::Rollback: title("联网失败","WI-FI ERROR");foot("恢复原配置","ROLL BACK");break;
            case View::NoNetwork: title("网络连接失败","NO NETWORK");foot("短按配网","PRESS FOR SETUP");break;
            case View::StorageError: title("存储异常","NVS ERROR");foot("检查存储空间","CHECK FLASH");break;
            case View::WebError: title("启动失败","WEB ERROR");foot("管理页异常","WEB UNAVAILABLE");break;
            case View::Saved: title("已暂存","SAVED");foot("即将重启试连","RESTARTING");break;
            case View::Check: title("服务检测","TEST SERVER");foot("请稍候","PLEASE WAIT");break;
            case View::Greeting: title("等待问候","GREETING");foot("短按结束","PRESS TO END");break;
            case View::Retry: title("重新连接","RECONNECT");foot("短按取消","PRESS TO CANCEL");break;
            default: title("连接中","CONNECTING");foot("短按取消","PRESS TO CANCEL");break;
        }
    }
};
} // namespace
void render(Frame& out,const Screen& s) {
    out.fill(0);
    Canvas c{out};
    switch (s.view) {
        case View::Clock: c.clock(s);break;
        case View::Weather: c.weather(s);break;
        case View::Calendar: c.calendar(s);break;
        case View::Listen: c.listen(s);break;
        case View::Think: case View::Answer: c.message(s);break;
        case View::Device: case View::Hotspot: case View::Setup: c.setup(s);break;
        case View::AgentSetup: c.agent_setup(s);break;
        case View::Error: c.error(s);break;
        default: c.status(s);break;
    }
}
} // namespace yee::ui
