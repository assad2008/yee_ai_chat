idf_component_register(SRCS "app_main.cpp" "voice.cpp"
    INCLUDE_DIRS "."
    PRIV_REQUIRES agent audio admin network storage ui diagnostics xmini_c3
                  esp_timer nvs_flash esp_hw_support esp_system esp_wifi esp_pm esp_app_format)
