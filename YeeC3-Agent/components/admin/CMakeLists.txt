idf_component_register(SRCS "routes.cpp" INCLUDE_DIRS "include" REQUIRES diagnostics control
    PRIV_REQUIRES esp_http_server json esp_timer storage esp_system heap network esp_hw_support spi_flash app_update esp_app_format xmini_c3
    EMBED_TXTFILES "../../web/index.html")
