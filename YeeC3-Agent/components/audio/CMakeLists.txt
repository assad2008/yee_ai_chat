idf_component_register(SRCS "capture.cpp" INCLUDE_DIRS "include")
target_compile_definitions(${COMPONENT_LIB} PRIVATE YEE_STALE_FRAMES=${YEE_STALE_FRAMES})
