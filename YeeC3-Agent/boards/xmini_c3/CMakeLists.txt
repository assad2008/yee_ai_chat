idf_component_register(SRCS "board.cpp" "codec.cpp" "led.cpp" "battery.cpp"
    INCLUDE_DIRS "include" REQUIRES audio esp_driver_gpio esp_driver_i2c
    PRIV_REQUIRES esp_driver_i2s esp_driver_rmt efuse spi_flash esp_adc)
target_compile_definitions(${COMPONENT_LIB} PRIVATE YEE_INPUT_GAIN_DB=${YEE_INPUT_GAIN_DB})
