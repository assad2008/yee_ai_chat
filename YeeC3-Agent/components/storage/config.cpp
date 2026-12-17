#include "settings.hpp"
#include "cJSON.h"
#include <memory>
#include <cstring>

namespace yee {
namespace {
constexpr const char* bad_chars=R"({"error":"配置含有无效字符"})";
constexpr const char* incomplete=R"({"error":"请完整填写配置并检查字段长度"})";

bool envelope(const char* body,size_t n) {
    return body && n && n<=2048 && !std::memchr(body,0,n) && !std::strstr(body,"\\u0000");
}
template<size_t N> bool copy_field(cJSON* root,const char* name,char (&out)[N]) {
    auto* item=cJSON_GetObjectItemCaseSensitive(root,name);
    if (!cJSON_IsString(item) || !item->valuestring[0] || std::strlen(item->valuestring)>=N)
        return false;
    std::strcpy(out,item->valuestring);
    return true;
}
std::unique_ptr<cJSON,decltype(&cJSON_Delete)> parse(const char* body,size_t n) {
    return {cJSON_ParseWithLengthOpts(body,n+1,nullptr,true),cJSON_Delete};
}
} // namespace

const char* parse_network(const char* body,size_t n,const Settings* saved,Settings& s,
                          const WifiBook* book) {
    if (!envelope(body,n)) return bad_chars;
    auto obj=parse(body,n);
    auto* ssid=cJSON_GetObjectItemCaseSensitive(obj.get(),"ssid");
    if (!obj || !cJSON_IsString(ssid) || !ssid->valuestring[0] ||
        std::strlen(ssid->valuestring)>=sizeof(s.ssid))
        return R"({"error":"请填写 2.4 GHz Wi-Fi 名称"})";
    s=saved?*saved:Settings{};
    std::strcpy(s.ssid,ssid->valuestring);
    const char* known=nullptr;
    if (saved && saved->ssid[0] && !std::strcmp(s.ssid,saved->ssid)) known=saved->pass;
    if (book) {
        const auto* entry=wifi_find(*book,s.ssid);
        if (entry && entry->pass[0]) known=entry->pass;
    }
    auto* pass=cJSON_GetObjectItemCaseSensitive(obj.get(),"pass");
    if (cJSON_IsString(pass) && pass->valuestring[0]) {
        if (std::strlen(pass->valuestring)>=sizeof(s.pass))
            return R"({"error":"Wi-Fi 密码过长"})";
        std::strcpy(s.pass,pass->valuestring);
    } else if (!known || !known[0]) {
        return R"({"error":"新网络必须填写 Wi-Fi 密码"})";
    } else {
        if (std::strlen(known)>=sizeof(s.pass))
            return R"({"error":"Wi-Fi 密码过长"})";
        std::strcpy(s.pass,known);
    }
    if (!valid_network(s))
        return R"({"error":"请检查 Wi-Fi 名称和密码"})";
    return nullptr;
}

const char* parse_service(const char* body,size_t n,const Settings& active,Settings& s) {
    if (!envelope(body,n)) return bad_chars;
    auto obj=parse(body,n);
    auto* v=cJSON_GetObjectItemCaseSensitive(obj.get(),"volume");
    auto* root=cJSON_GetObjectItemCaseSensitive(obj.get(),"root");
    if (!obj || !cJSON_IsString(root) || !root->valuestring[0] ||
        std::strlen(root->valuestring)>=sizeof(s.root) ||
        !cJSON_IsBool(cJSON_GetObjectItemCaseSensitive(obj.get(),"greeting")) ||
        !cJSON_IsBool(cJSON_GetObjectItemCaseSensitive(obj.get(),"allow_http")) ||
        (v && (!cJSON_IsNumber(v) || v->valuedouble!=v->valueint)))
        return incomplete;
    s=active;
    std::strcpy(s.root,root->valuestring);
    auto* token=cJSON_GetObjectItemCaseSensitive(obj.get(),"token");
    if (cJSON_IsString(token) && token->valuestring[0]) {
        if (std::strlen(token->valuestring)>=sizeof(s.token))
            return R"({"error":"设备令牌过长"})";
        std::strcpy(s.token,token->valuestring);
    } else if (std::strcmp(s.root,active.root)) {
        return R"({"error":"更换服务地址时必须重新填写设备令牌"})";
    }
    // Volume moved to the independent preference record. Legacy pages may
    // still submit it; newer pages omit it and keep the active value.
    if (v) s.volume=v->valueint;
    s.expect_greeting=cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(obj.get(),"greeting"));
    s.allow_http=cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(obj.get(),"allow_http"));
    if (!valid(s))
        return R"({"error":"请检查服务地址、令牌和音量"})";
    return nullptr;
}
} // namespace yee
