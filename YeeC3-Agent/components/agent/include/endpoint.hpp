#pragma once
#include <string>
namespace yee {
bool endpoint(const std::string& root, bool allow_http, std::string& ws);
bool valid_token(const std::string& token);
}
