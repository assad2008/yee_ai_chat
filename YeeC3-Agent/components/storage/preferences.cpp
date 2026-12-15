#include "preferences.hpp"
#include "nvs.h"
#include <cstring>
#include <cstddef>

namespace yee {
namespace {
constexpr uint32_t kMagic=0x59505246u; // "YPRF"
constexpr uint32_t kVersion=1;
constexpr const char* kKey="prefs_v1";
constexpr const char* kNamespace="yee_voice";
struct Record {
    uint32_t magic;
    uint32_t version;
    int32_t volume_raw;
    int32_t brightness;
    uint32_t dim_s;
    uint32_t off_s;
    uint8_t captions;
    uint8_t reserved[3];
    uint32_t saved_revision;
    uint32_t checksum;
};
bool valid(const Record& r) {
    if (r.volume_raw<0 || r.volume_raw>80) return false;
    if (r.brightness<1 || r.brightness>100) return false;
    if (!(r.dim_s==0 || (r.dim_s>=5 && r.dim_s<=3600))) return false;
    if (!(r.off_s==0 || (r.off_s>=10 && r.off_s<=7200))) return false;
    if (r.dim_s && r.off_s && r.dim_s>=r.off_s) return false;
    if (r.captions>1) return false;
    return true;
}
uint32_t checksum(const Record& r) {
    const auto* bytes=reinterpret_cast<const uint8_t*>(&r);
    const size_t length=offsetof(Record,checksum);
    uint32_t h=2166136261u;
    for (size_t i=0;i<length;++i) { h^=bytes[i]; h*=16777619u; }
    return h;
}
Record make_record(const ControlPreferences& p) {
    Record r{};
    r.magic=kMagic;
    r.version=kVersion;
    r.volume_raw=p.volume_raw;
    r.brightness=p.brightness;
    r.dim_s=p.dim_s;
    r.off_s=p.off_s;
    r.captions=p.captions;
    r.saved_revision=p.saved_revision;
    r.checksum=checksum(r);
    return r;
}
} // namespace

bool prefs_load(ControlPreferences& out,bool& exists) {
    exists=false;
    nvs_handle_t n;
    if (nvs_open(kNamespace,NVS_READONLY,&n)!=ESP_OK) return false;
    Record raw{};
    size_t length=sizeof(raw);
    const auto status=nvs_get_blob(n,kKey,&raw,&length);
    nvs_close(n);
    if (status==ESP_ERR_NVS_NOT_FOUND) return false;
    exists=true;
    if (status!=ESP_OK || length!=sizeof(raw)) return false;
    if (raw.magic!=kMagic || raw.version!=kVersion || !valid(raw) || raw.checksum!=checksum(raw))
        return false;
    out.volume_raw=raw.volume_raw;
    out.brightness=raw.brightness;
    out.dim_s=raw.dim_s;
    out.off_s=raw.off_s;
    out.captions=raw.captions;
    out.saved_revision=raw.saved_revision;
    return true;
}

bool prefs_save(const ControlPreferences& prefs) {
    if (prefs.volume_raw<0 || prefs.volume_raw>80 || prefs.brightness<1 || prefs.brightness>100 ||
        !(prefs.dim_s==0 || (prefs.dim_s>=5 && prefs.dim_s<=3600)) ||
        !(prefs.off_s==0 || (prefs.off_s>=10 && prefs.off_s<=7200)) ||
        (prefs.dim_s && prefs.off_s && prefs.dim_s>=prefs.off_s) || prefs.captions>1)
        return false;
    const Record record=make_record(prefs);
    nvs_handle_t n;
    if (nvs_open(kNamespace,NVS_READWRITE,&n)!=ESP_OK) return false;
    const auto status=nvs_set_blob(n,kKey,&record,sizeof(record));
    const auto committed=nvs_commit(n);
    nvs_close(n);
    if (status!=ESP_OK || committed!=ESP_OK) return false;
    ControlPreferences check{};
    bool exists=false;
    if (!prefs_load(check,exists)) return false;
    return check.volume_raw==prefs.volume_raw && check.brightness==prefs.brightness &&
        check.dim_s==prefs.dim_s && check.off_s==prefs.off_s &&
        check.captions==prefs.captions && check.saved_revision==prefs.saved_revision;
}
} // namespace yee
