idf_component_register(
    SRCS "main.c"
    INCLUDE_DIRS "." "${CMAKE_CURRENT_LIST_DIR}/../.."
    PRIV_REQUIRES esp_driver_usb_serial_jtag esp_timer
)
target_link_libraries(${COMPONENT_LIB} INTERFACE "${CMAKE_CURRENT_LIST_DIR}/../../libblood_net_slip.a")
