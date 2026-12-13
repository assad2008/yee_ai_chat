#include "settings.hpp"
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
    CHECK(factory_reset() && !load("active",tmp) && !load("pending",tmp) && blobs.empty());
    std::puts("PASS network-only setup, service edits, token retention, power loss and write failure");
}
