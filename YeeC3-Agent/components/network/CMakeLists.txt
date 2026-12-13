idf_component_register(SRCS "wifi.cpp" INCLUDE_DIRS "include" REQUIRES storage
    PRIV_REQUIRES esp_netif esp_event esp_wifi esp_timer esp_hw_support esp_system lwip)
