#include "endpoint.hpp"
#include <algorithm>

namespace yee {
static bool visible(unsigned char ch) { return ch >= 33 && ch <= 126; }
bool valid_token(const std::string& token) {
    return !token.empty() && token.size()<=256 && std::all_of(token.begin(), token.end(), visible);
}
bool endpoint(const std::string& root, bool allow_http, std::string& ws) {
    ws.clear();
    if (root.rfind("wss://",0)==0 || root.rfind("ws://",0)==0) {
        if (root.size()>190) return false;
        return endpoint("http"+root.substr(2),allow_http,ws);
    }
    bool tls = root.rfind("https://",0)==0;
    if (!tls && !(allow_http && root.rfind("http://",0)==0)) return false;
    if (root.size()>192 || !std::all_of(root.begin(),root.end(),visible) ||
        root.find_first_of("@?#\\")!=std::string::npos) return false;
    std::string tail = root.substr(tls ? 8 : 7);
    while (!tail.empty() && tail.back()=='/') tail.pop_back();
    auto host = tail.substr(0,tail.find('/'));
    const auto colon = host.find(':');
    if (colon!=std::string::npos) {
        const auto port = host.substr(colon+1);
        if (port.empty() || port.size()>5 || port.find_first_not_of("0123456789")!=std::string::npos)
            return false;
        unsigned n = 0;
        for (char ch:port) n = n*10+unsigned(ch-'0');
        if (n==0 || n>65535) return false;
        host.resize(colon);
    }
    if (host.empty() || host.front()=='.' || host.back()=='.' ||
        host.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-.")!=std::string::npos)
        return false;
    if (tail.find("//")!=std::string::npos || tail.find("..")!=std::string::npos) return false;
    while (tail.size()>=3 && tail.compare(tail.size()-3,3,"/ws")==0) tail.resize(tail.size()-3);
    ws = (tls ? "wss://" : "ws://") + tail + "/ws";
    return true;
}
}  // namespace yee
