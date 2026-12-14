#include "probe.hpp"
#include "cJSON.h"
#include <atomic>
#include <cstring>
#include <memory>
namespace yee {
namespace {
std::atomic<bool> voice_first{false};
}
void set_voice_priority(bool active) { voice_first.store(active,std::memory_order_relaxed); }
bool voice_priority() { return voice_first.load(std::memory_order_relaxed); }
std::string service_root(const std::string& ws) {
    if ((ws.rfind("wss://",0)!=0 && ws.rfind("ws://",0)!=0) ||
        ws.size()<9 || ws.compare(ws.size()-3,3,"/ws")!=0) return {};
    return "http"+ws.substr(2,ws.size()-5);
}
const char* check_name(Check value) {
    static const char* names[]={"untested","running","ready","mock","offline","clock","network",
        "auth","http","format","storage","unconfigured","too_large"};
    return names[static_cast<unsigned>(value)];
}
bool parse_check(Probe& out,bool device,int status,const char* body,size_t length) {
    out.http=status;
    if (status==401 || status==403) { out.result=Check::Auth; return false; }
    if (status!=200) { out.result=Check::Http; return false; }
    out.result=Check::Format;
    if (!body || !length) return false;
    const char* end=nullptr;
    std::unique_ptr<cJSON,decltype(&cJSON_Delete)> root(
        cJSON_ParseWithLengthOpts(body,length,&end,false),cJSON_Delete);
    if (!cJSON_IsObject(root.get())) return false;
    while (end<body+length && (*end==' ' || *end=='\r' || *end=='\n' || *end=='\t')) ++end;
    if (end!=body+length) return false;
    auto field=[&](const char* key){return cJSON_GetObjectItemCaseSensitive(root.get(),key);};
    // Version is optional for compatibility with older servers. Keep the last
    // valid value when a response omits it (for example a heartbeat).
    const auto* version=field("version");
    if (cJSON_IsString(version) && version->valuestring) {
        const char* value=version->valuestring;
        const size_t n=std::strlen(value);
        bool valid=n>0 && n<sizeof(out.version);
        for (size_t i=0;valid && i<n;++i) {
            const unsigned char c=static_cast<unsigned char>(value[i]);
            if (c<0x20 || c>0x7e) valid=false;
        }
        if (valid) std::memcpy(out.version,value,n+1);
    }
    if (!device) {
        if (!cJSON_IsBool(field("ok")) || !cJSON_IsBool(field("mock_pipeline"))) return false;
        if (!cJSON_IsTrue(field("ok"))) { out.result=Check::Storage; return false; }
        out.mock=cJSON_IsTrue(field("mock_pipeline"));
        const auto idle=field("idle_timeout_s");
        if (cJSON_IsNumber(idle) && idle->valuedouble>0 && idle->valuedouble<=86400)
            out.idle_s=uint32_t(idle->valuedouble);
        out.result=Check::Running;
        return true;
    }
    if (!cJSON_IsBool(field("configured")) || !cJSON_IsBool(field("nls_configured")) ||
        !cJSON_IsBool(field("llm_configured"))) return false;
    out.heartbeat=cJSON_IsTrue(field("heartbeat"));
    if (cJSON_IsBool(field("mock_pipeline"))) out.mock=cJSON_IsTrue(field("mock_pipeline"));
    out.authenticated=true; // API accepted the request, not proof that auth is enforced.
    out.nls=cJSON_IsTrue(field("nls_configured"));
    out.llm=cJSON_IsTrue(field("llm_configured"));
    if (out.mock) out.result=Check::Mock;
    else out.result=(cJSON_IsTrue(field("configured")) && out.nls && out.llm)
                    ?Check::Ready:Check::Unconfigured;
    return true;
}
} // namespace yee
