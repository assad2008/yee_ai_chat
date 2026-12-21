idf_component_register(SRCS "wire_format.cpp" "session.cpp" "endpoint.cpp" "conversation.cpp"
                            "ws_client.cpp" "device_api.cpp" "probe.cpp"
    INCLUDE_DIRS "include" REQUIRES audio control
    PRIV_REQUIRES json esp_timer esp_http_client mbedtls esp_app_format)
target_compile_definitions(${COMPONENT_LIB} PRIVATE
    YEE_TAIL_QUIET_MS=${YEE_TAIL_QUIET_MS}
    YEE_TAIL_LOUD_MS=${YEE_TAIL_LOUD_MS})
