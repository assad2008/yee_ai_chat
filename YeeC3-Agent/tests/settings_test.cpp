#include "settings.hpp"
#include "preferences.hpp"
#include "nvs.h"
#include <cstdlib>
#include <cstdio>
#include <string>
using namespace yee;
#define CHECK(x) do { if (!(x)) { std::fprintf(stderr,"line %d: %s\n",__LINE__,#x); std::exit(1); } } while(0)
int main() {
    Settings active,candidate,tmp;
    CHECK(active.volume==60);
    const std::string net=R"({"ssid":"home","pass":"12345678"})";
    const std::string svc=R"({"root":"https://agent","token":"token1","volume":35,"greeting":true,"allow_http":false})";
    CHECK(!load("active",tmp));
    CHECK(!parse_network(net.c_str(),net.size(),nullptr,active));
    CHECK(!valid(active) && valid_network(active) && !service_ready(active));
    CHECK(stage(active) && load("pending",tmp) && discard() && promote(tmp));
    CHECK(load("active",tmp) && !service_ready(tmp));

    // An unchanged network may omit the password; a new network may not.
    const std::string net_keep=R"({"ssid":"home","pass":""})";
    Settings kept;
    CHECK(!parse_network(net_keep.c_str(),net_keep.size(),&tmp,kept));
    CHECK(std::string(kept.pass)=="12345678");
    const std::string net_other=R"({"ssid":"other","pass":""})";
    CHECK(parse_network(net_other.c_str(),net_other.size(),&tmp,candidate));

    // Service settings are added after the device is online.
    CHECK(!parse_service(svc.c_str(),svc.size(),tmp,candidate));
    CHECK(service_ready(candidate) && valid(candidate));
    const std::string svc_keep=R"({"root":"https://agent","token":"","volume":20,"greeting":false,"allow_http":false})";
    Settings updated;
    CHECK(!parse_service(svc_keep.c_str(),svc_keep.size(),candidate,updated));
    CHECK(std::string(updated.token)=="token1" && updated.volume==20 && !updated.expect_greeting);
    const std::string svc_no_volume=R"({"root":"https://agent","token":"","greeting":true,"allow_http":false})";
    Settings kept_volume;
    CHECK(!parse_service(svc_no_volume.c_str(),svc_no_volume.size(),candidate,kept_volume));
    CHECK(kept_volume.volume==35 && std::string(kept_volume.token)=="token1");
    const std::string svc_other=R"({"root":"https://other","token":"","volume":20,"greeting":false,"allow_http":false})";
    CHECK(parse_service(svc_other.c_str(),svc_other.size(),candidate,tmp));

    // Network edits preserve an existing service configuration.
    const std::string net_full=R"({"ssid":"other","pass":"abcdefgh"})";
    Settings mixed;
    CHECK(!parse_network(net_full.c_str(),net_full.size(),&candidate,mixed));
    CHECK(std::string(mixed.ssid)=="other" && std::string(mixed.token)=="token1" && service_ready(mixed));

    auto bad_net=[&](std::string from,std::string to) {
        auto text=net;
        text.replace(text.find(from),from.size(),to);
        return parse_network(text.c_str(),text.size(),&tmp,kept)!=nullptr;
    };
    CHECK(bad_net("12345678","1234567"));
    CHECK(bad_net("home",std::string(33,'a')));
    CHECK(bad_net("home","home\\u0000other"));
    CHECK(parse_network("{}",2,nullptr,kept)!=nullptr);

    auto bad_svc=[&](std::string from,std::string to) {
        auto text=svc;
        text.replace(text.find(from),from.size(),to);
        return parse_service(text.c_str(),text.size(),candidate,tmp)!=nullptr;
    };
    CHECK(bad_svc("35","81") && bad_svc("35","20.5"));
    CHECK(bad_svc("true","1") && bad_svc("false","1"));
    CHECK(bad_svc("https://agent","http://agent"));
    CHECK(bad_svc("token1","bad token"));
    CHECK(bad_svc("https://agent",std::string(200,'a')));
    CHECK(parse_service("{}",2,candidate,tmp)!=nullptr);

    // Promote the full configuration, then exercise rollback bookkeeping.
    CHECK(promote(candidate) && load("active",tmp) && service_ready(tmp));
    CHECK(stage(mixed) && load("pending",tmp) && discard());
    CHECK(!load("pending",tmp) && load("active",tmp) && std::string(tmp.root)=="https://agent");
    reject_write=true;
    CHECK(!stage(mixed) && !promote(mixed));
    CHECK(load("active",tmp) && std::string(tmp.ssid)=="home");
    reject_write=false;
    CHECK(promote(mixed) && load("active",tmp) && std::string(tmp.ssid)=="other");
    blobs["active"].resize(4);
    CHECK(!load("active",tmp));
    ControlPreferences prefs{};
    bool exists=false;
    CHECK(!prefs_load(prefs,exists) && !exists);
    prefs=ControlPreferences{};
    prefs.volume_raw=44;
    prefs.brightness=60;
    prefs.dim_s=30;
    prefs.off_s=120;
    prefs.captions=0;
    prefs.saved_revision=7;
    CHECK(prefs_save(prefs));
    ControlPreferences loaded{};
    exists=false;
    CHECK(prefs_load(loaded,exists) && exists);
    CHECK(loaded.volume_raw==44 && loaded.brightness==60 && loaded.dim_s==30 &&
          loaded.off_s==120 && loaded.captions==0 && loaded.saved_revision==7);
    // Corrupted record is rejected without touching the old Settings blob.
    blobs["prefs_v1"][0]^=0xFF;
    CHECK(!prefs_load(loaded,exists) && exists);
    CHECK(prefs_save(prefs));
    CHECK(factory_reset() && !load("active",tmp) && !load("pending",tmp) && blobs.empty());

    // Multi-network credential book and legacy migration.
    WifiBook book;
    CHECK(!wifi_book_load(book) && book.count==0);
    Settings first;
    CHECK(!parse_network(net.c_str(),net.size(),nullptr,first));
    CHECK(stage(first) && promote(first));
    CHECK(wifi_book_load(book) && book.count==1 &&
          std::string(book.entries[0].ssid)=="home");
    blobs.erase("wifi_book");
    CHECK(wifi_book_load(book) && book.count==1 &&
          std::string(book.entries[0].ssid)=="home");
    CHECK(wifi_remember(book,"office","office123") && wifi_book_save(book));
    CHECK(wifi_book_load(book) && book.count==2 &&
          std::string(book.entries[0].ssid)=="office" &&
          std::string(book.entries[1].ssid)=="home");
    Settings from_book;
    const std::string net_saved=R"({"ssid":"home","pass":""})";
    CHECK(!parse_network(net_saved.c_str(),net_saved.size(),nullptr,from_book,&book));
    CHECK(std::string(from_book.ssid)=="home" && std::string(from_book.pass)=="12345678");
    const std::string net_new_empty=R"({"ssid":"new","pass":""})";
    CHECK(parse_network(net_new_empty.c_str(),net_new_empty.size(),nullptr,tmp,&book)!=nullptr);
    CHECK(wifi_remember(book,"office","newpass88") && book.count==2 &&
          std::string(book.entries[0].pass)=="newpass88");
    for (int i=0;i<7;++i) {
        char ssid[16]={}, pass[16]={};
        std::snprintf(ssid,sizeof(ssid),"net%d",i);
        std::snprintf(pass,sizeof(pass),"pass%04d",i);
        CHECK(wifi_remember(book,ssid,pass));
    }
    CHECK(book.count==kMaxWifiNetworks);
    CHECK(wifi_remember(book,"overflow","pass9999"));
    CHECK(book.count==kMaxWifiNetworks &&
          !wifi_find(book,"home") && wifi_find(book,"overflow"));
    CHECK(wifi_forget(book,"overflow") && book.count==kMaxWifiNetworks-1 &&
          !wifi_find(book,"overflow"));
    CHECK(wifi_book_save(book));
    CHECK(wifi_book_load(book) && book.count==kMaxWifiNetworks-1 &&
          std::string(book.entries[0].ssid)=="net6");
    Settings second;
    const std::string net_net3_empty=R"({"ssid":"net3","pass":""})";
    CHECK(!parse_network(net_net3_empty.c_str(),net_net3_empty.size(),nullptr,second,&book));
    CHECK(std::string(second.pass)=="pass0003");
    CHECK(promote(second));
    CHECK(wifi_book_load(book) && book.count==kMaxWifiNetworks-1 &&
          std::string(book.entries[0].ssid)=="net3");
    CHECK(factory_reset() && blobs.empty());
    std::puts("PASS network-only setup, service edits, token retention, power loss, write failure and preferences");
}
