idf_component_register(SRCS "oled.cpp" "screen.cpp" INCLUDE_DIRS "include"
    REQUIRES esp_driver_i2c diagnostics)
