idf_component_register(
    SRCS "main.c"
    INCLUDE_DIRS "." "${CMAKE_CURRENT_LIST_DIR}/../.."
    PRIV_REQUIRES esp_wifi nvs_flash esp_event esp_timer esp_driver_usb_serial_jtag
)
target_link_libraries(${COMPONENT_LIB} INTERFACE "${CMAKE_CURRENT_LIST_DIR}/../../libblood_net_wifi.a")
