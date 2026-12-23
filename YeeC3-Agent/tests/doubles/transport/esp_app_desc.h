#pragma once
struct FakeApp { const char* version="test"; };
inline const FakeApp* esp_app_get_description() { static FakeApp app; return &app; }
