#pragma once
// Minimal in-memory blob storage for exercising the production settings code.
#include <map>
#include <string>
#include <cstring>
using nvs_handle_t=int;
constexpr int ESP_OK=0, ESP_ERR_NVS_NOT_FOUND=1, NVS_READONLY=0, NVS_READWRITE=1;
inline std::map<std::string,std::string> blobs;
inline bool reject_write=false;
inline int nvs_open(const char*,int,nvs_handle_t* handle) { *handle=1; return ESP_OK; }
inline int nvs_commit(nvs_handle_t) { return ESP_OK; }
inline void nvs_close(nvs_handle_t) {}
inline int nvs_get_blob(nvs_handle_t,const char* key,void* out,size_t* n) {
    auto it=blobs.find(key);
    if (it==blobs.end() || it->second.size()>*n) return ESP_ERR_NVS_NOT_FOUND;
    *n=it->second.size();
    std::memcpy(out,it->second.data(),*n);
    return ESP_OK;
}
inline int nvs_set_blob(nvs_handle_t,const char* key,const void* value,size_t n) {
    if (reject_write) return -1;
    blobs[key]=std::string(static_cast<const char*>(value),n);
    return ESP_OK;
}
inline int nvs_erase_key(nvs_handle_t,const char* key) {
    return blobs.erase(key)?ESP_OK:ESP_ERR_NVS_NOT_FOUND;
}
inline int nvs_erase_all(nvs_handle_t) {
    if (reject_write) return -1;
    blobs.clear();
    return ESP_OK;
}
