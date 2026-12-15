idf_component_register(SRCS "settings.cpp" "config.cpp" "preferences.cpp" INCLUDE_DIRS "include" REQUIRES control PRIV_REQUIRES nvs_flash agent json)
