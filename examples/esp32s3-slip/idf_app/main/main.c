#include <stdio.h>
#include <stdint.h>
#include <inttypes.h>
#include "esp_timer.h"
#include "esp_log.h"
#include "driver/usb_serial_jtag.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "blood_net_slip.h"

uint64_t esp_slip_read(uint8_t *dst, size_t len) {
    if (dst == NULL || len == 0) return 0;
    int n = usb_serial_jtag_read_bytes(dst, len, pdMS_TO_TICKS(5));
    return (n > 0) ? (uint64_t)n : 0;
}

uint64_t esp_slip_write(const uint8_t *src, size_t len) {
    if (src == NULL || len == 0) return 0;
    size_t sent = 0;
    while (sent < len) {
        int n = usb_serial_jtag_write_bytes(src + sent, len - sent, pdMS_TO_TICKS(50));
        if (n <= 0) break;
        sent += (size_t)n;
    }
    return (uint64_t)sent;
}

uint64_t esp_now_ms(void) {
    return (uint64_t)(esp_timer_get_time() / 1000);
}

void app_main(void) {
    vTaskDelay(pdMS_TO_TICKS(1000));

    int64_t t0 = esp_timer_get_time();
    uint32_t mask = blood_net_selftest();
    int64_t t1 = esp_timer_get_time();

    printf("\nBLOOD_NET_ESP32S3_SELFTEST mask=0x%02" PRIx32 " (expect 0x7f) elapsed_us=%" PRId64 "\n",
           mask, t1 - t0);
    printf("BLOOD_NET_ESP32S3_SLIP_READY ip=10.0.0.2/24 udp_echo=7000 tcp_echo=7001\n");
    fflush(stdout);
    vTaskDelay(pdMS_TO_TICKS(100));

    // Silence IDF logs before taking over USB-Serial-JTAG for binary RFC 1055 SLIP framing.
    esp_log_level_set("*", ESP_LOG_NONE);

    usb_serial_jtag_driver_config_t usb_cfg = {
        .rx_buffer_size = 2048,
        .tx_buffer_size = 2048,
    };
    usb_serial_jtag_driver_install(&usb_cfg);

    // Enters Blood's pure Interface.poll + UDP echo loop (does not return).
    blood_net_slip_run();
}
