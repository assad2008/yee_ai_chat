#pragma once
#include "control.hpp"
namespace yee {
// Independent preference record stored under key "prefs_v1" in namespace
// "yee_voice". The old Settings blob layout is never changed.
bool prefs_load(ControlPreferences& out, bool& exists);
bool prefs_save(const ControlPreferences& prefs);
}
