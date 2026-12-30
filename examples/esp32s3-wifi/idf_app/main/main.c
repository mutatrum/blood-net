#include <stdio.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <inttypes.h>

#include "sdkconfig.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_err.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "esp_private/wifi.h"
#include "esp_private/wifi_os_adapter.h"
#include "nvs_flash.h"
#include "driver/usb_serial_jtag.h"

#include "blood_net_wifi.h"

static const char *TAG = "blood_wifi";

// Native Xtensa TLS (.flash.tdata ~4.5 KiB) is carved out of every FreeRTOS task stack.
// Pad Wi-Fi driver tasks created via wifi_osi_funcs_t so the 4-way WPA2/WPA3 handshake has
// ample headroom beyond the default 6656 B Wi-Fi task stack.
#define WIFI_TLS_STACK_PAD 6144U
static wifi_osi_funcs_t s_wifi_osi;
static int32_t (*s_orig_task_create_pinned)(void *, const char *, uint32_t, void *, uint32_t, void *, uint32_t) = NULL;
static int32_t (*s_orig_task_create)(void *, const char *, uint32_t, void *, uint32_t, void *) = NULL;

static int32_t wifi_task_create_pinned_wrap(void *fn, const char *name, uint32_t stack_depth,
                                            void *param, uint32_t prio, void *handle, uint32_t core_id) {
    return s_orig_task_create_pinned(fn, name, stack_depth + WIFI_TLS_STACK_PAD, param, prio, handle, core_id);
}

static int32_t wifi_task_create_wrap(void *fn, const char *name, uint32_t stack_depth,
                                     void *param, uint32_t prio, void *handle) {
    return s_orig_task_create(fn, name, stack_depth + WIFI_TLS_STACK_PAD, param, prio, handle);
}

// Bounded static RX ring buffer: filled on ESP-IDF's Wi-Fi task (never calls Blood)
// and drained exclusively on app_main's single Blood polling task.
#define WIFI_C_RX_SLOTS 8
#define WIFI_C_MAX_FRAME 1536

static uint8_t s_rx_ring[WIFI_C_RX_SLOTS][WIFI_C_MAX_FRAME];
static uint16_t s_rx_lens[WIFI_C_RX_SLOTS];
static uint32_t s_rx_head = 0;
static uint32_t s_rx_tail = 0;
static uint32_t s_rx_count = 0;
static uint32_t s_rx_drops = 0;
static portMUX_TYPE s_rx_mux = portMUX_INITIALIZER_UNLOCKED;

static volatile int s_link_up = 0;
static volatile bool s_has_creds = false;
static volatile bool s_auto_reconnect = false;
static uint8_t s_sta_mac[6] = {0};

static char s_con_line[256];
static size_t s_con_len = 0;

static void rx_ring_clear(void) {
    portENTER_CRITICAL(&s_rx_mux);
    s_rx_head = 0;
    s_rx_tail = 0;
    s_rx_count = 0;
    portEXIT_CRITICAL(&s_rx_mux);
}

// Runs in ESP-IDF's Wi-Fi task context: copy raw 802.3 frame and immediately free `eb`.
static esp_err_t wifi_rx_cb(void *buffer, uint16_t len, void *eb) {
    if (buffer != NULL && len > 0 && len <= WIFI_C_MAX_FRAME) {
        portENTER_CRITICAL(&s_rx_mux);
        if (s_rx_count < WIFI_C_RX_SLOTS) {
            memcpy(s_rx_ring[s_rx_tail], buffer, len);
            s_rx_lens[s_rx_tail] = len;
            s_rx_tail = (s_rx_tail + 1U) % WIFI_C_RX_SLOTS;
            s_rx_count++;
        } else {
            s_rx_drops++;
        }
        portEXIT_CRITICAL(&s_rx_mux);
    }
    if (eb != NULL) {
        esp_wifi_internal_free_rx_buffer(eb);
    }
    return ESP_OK;
}

static void wifi_event_handler(void *arg, esp_event_base_t event_base, int32_t event_id, void *event_data) {
    (void)arg;
    if (event_base != WIFI_EVENT) {
        return;
    }
    switch (event_id) {
        case WIFI_EVENT_STA_START:
            if (s_has_creds) {
                esp_wifi_connect();
            }
            break;
        case WIFI_EVENT_STA_CONNECTED:
            rx_ring_clear();
            esp_wifi_internal_reg_rxcb(WIFI_IF_STA, wifi_rx_cb);
            __atomic_store_n(&s_link_up, 1, __ATOMIC_RELEASE);
            break;
        case WIFI_EVENT_STA_DISCONNECTED: {
            const wifi_event_sta_disconnected_t *ev = (const wifi_event_sta_disconnected_t *)event_data;
            __atomic_store_n(&s_link_up, 0, __ATOMIC_RELEASE);
            esp_wifi_internal_reg_rxcb(WIFI_IF_STA, NULL);
            rx_ring_clear();
            if (ev != NULL) {
                ESP_LOGW(TAG, "STA disconnected (reason=%u)", (unsigned)ev->reason);
            }
            if (s_auto_reconnect && s_has_creds) {
                esp_wifi_connect();
            }
            break;
        }
        default:
            break;
    }
}

// ---------------------------------------------------------------------------
// Extern symbols invoked by Blood's `EspWifiIo` service (app_main task only)
// ---------------------------------------------------------------------------

uint64_t esp_wifi_get_mac_bytes(uint8_t *dst, size_t len) {
    if (dst == NULL || len < 6) return 0;
    memcpy(dst, s_sta_mac, 6);
    return 6;
}

uint64_t esp_wifi_link_up(void) {
    return (uint64_t)__atomic_load_n(&s_link_up, __ATOMIC_ACQUIRE);
}

uint64_t esp_wifi_rx_pop(uint8_t *dst, size_t cap) {
    if (dst == NULL || cap == 0) return 0;
    uint16_t out_len = 0;
    portENTER_CRITICAL(&s_rx_mux);
    if (s_rx_count > 0) {
        uint16_t frame_len = s_rx_lens[s_rx_head];
        if (frame_len <= cap) {
            memcpy(dst, s_rx_ring[s_rx_head], frame_len);
            out_len = frame_len;
        }
        s_rx_head = (s_rx_head + 1U) % WIFI_C_RX_SLOTS;
        s_rx_count--;
    }
    portEXIT_CRITICAL(&s_rx_mux);
    return (uint64_t)out_len;
}

uint64_t esp_wifi_tx_frame(const uint8_t *src, size_t len) {
    if (src == NULL || len == 0 || len > WIFI_C_MAX_FRAME) return 0;
    if (__atomic_load_n(&s_link_up, __ATOMIC_ACQUIRE) == 0) return 0;
    int rc = esp_wifi_internal_tx(WIFI_IF_STA, (void *)src, (uint16_t)len);
    // Gracefully return 0 on ESP_ERR_NO_MEM or transient TX failure so Blood retries/drops safely.
    return (rc == ESP_OK) ? 1 : 0;
}

uint64_t esp_wifi_connect_sta(const uint8_t *ssid, size_t ssid_len, const uint8_t *pass, size_t pass_len) {
    if (ssid == NULL || ssid_len == 0 || ssid_len > 32 || pass_len > 64) {
        return 0;
    }
    wifi_config_t wcfg;
    memset(&wcfg, 0, sizeof(wcfg));
    memcpy(wcfg.sta.ssid, ssid, ssid_len);
    if (pass != NULL && pass_len > 0) {
        memcpy(wcfg.sta.password, pass, pass_len);
        wcfg.sta.threshold.authmode = WIFI_AUTH_WPA_WPA2_PSK;
    } else {
        wcfg.sta.threshold.authmode = WIFI_AUTH_OPEN;
    }
    wcfg.sta.sae_pwe_h2e = WPA3_SAE_PWE_BOTH;
    wcfg.sta.pmf_cfg.capable = true;
    wcfg.sta.pmf_cfg.required = false;

    ESP_LOGI(TAG, "connect_sta ssid='%.*s' (len=%u) pass_len=%u",
             (int)ssid_len, (const char *)ssid, (unsigned)ssid_len, (unsigned)pass_len);

    s_auto_reconnect = false;
    s_has_creds = false;
    __atomic_store_n(&s_link_up, 0, __ATOMIC_RELEASE);
    esp_wifi_internal_reg_rxcb(WIFI_IF_STA, NULL);
    rx_ring_clear();

    // Stop STA cleanly so any in-flight scan/connect is cancelled synchronously before reconfiguring.
    (void)esp_wifi_stop();
    if (esp_wifi_set_config(WIFI_IF_STA, &wcfg) != ESP_OK) {
        (void)esp_wifi_start();
        return 0;
    }
    s_has_creds = true;
    s_auto_reconnect = true;
    if (esp_wifi_start() != ESP_OK) {
        return 0;
    }
    (void)esp_wifi_set_ps(WIFI_PS_NONE);
    return 1;
}

uint64_t esp_console_write(const uint8_t *src, size_t len) {
    if (src == NULL || len == 0) return 0;
    size_t sent = 0;
    while (sent < len) {
        int n = usb_serial_jtag_write_bytes(src + sent, len - sent, pdMS_TO_TICKS(50));
        if (n <= 0) break;
        sent += (size_t)n;
    }
    return (uint64_t)sent;
}

static bool console_in_wifi_password(void) {
    if (s_con_len < 6 || strncmp(s_con_line, "wifi ", 5) != 0) {
        return false;
    }
    size_t i = 5;
    while (i < s_con_len && s_con_line[i] == ' ') i++;
    while (i < s_con_len && s_con_line[i] != ' ') i++;
    while (i < s_con_len && s_con_line[i] == ' ') i++;
    return i <= s_con_len && (i > 5) && (s_con_line[i - 1] == ' ' || i < s_con_len);
}

uint64_t esp_console_read_line(uint8_t *dst, size_t cap) {
    if (dst == NULL || cap == 0) return 0;
    static bool s_prev_cr = false;
    uint8_t chunk[32];
    int n = usb_serial_jtag_read_bytes(chunk, sizeof(chunk), 0);
    for (int i = 0; i < n; i++) {
        uint8_t b = chunk[i];
        if (b == '\n' && s_prev_cr) {
            s_prev_cr = false;
            continue;
        }
        s_prev_cr = (b == '\r');
        if (b == '\r' || b == '\n') {
            const char *crlf = "\r\n";
            usb_serial_jtag_write_bytes(crlf, 2, pdMS_TO_TICKS(10));
            if (s_con_len > 0) {
                size_t out_n = (s_con_len < cap) ? s_con_len : cap;
                memcpy(dst, s_con_line, out_n);
                s_con_len = 0;
                return (uint64_t)out_n;
            }
        } else if (b == 0x08 || b == 0x7F) {
            if (s_con_len > 0) {
                s_con_len--;
                const char *bs = "\b \b";
                usb_serial_jtag_write_bytes(bs, 3, pdMS_TO_TICKS(10));
            }
        } else if (b >= 0x20 && b < 0x7F) {
            if (s_con_len < sizeof(s_con_line) - 1) {
                bool mask = console_in_wifi_password();
                s_con_line[s_con_len++] = (char)b;
                uint8_t echo = mask ? (uint8_t)'*' : b;
                usb_serial_jtag_write_bytes(&echo, 1, pdMS_TO_TICKS(10));
            }
        }
    }
    return 0;
}

uint64_t esp_now_ms(void) {
    return (uint64_t)(esp_timer_get_time() / 1000);
}

void esp_delay_ms(uint64_t ms) {
    TickType_t ticks = pdMS_TO_TICKS((uint32_t)ms);
    vTaskDelay((ticks > 0) ? ticks : 1);
}

void app_main(void) {
    vTaskDelay(pdMS_TO_TICKS(800));

    // Keep lwIP / esp_netif completely uninitialized; only bring up NVS + event loop + raw Wi-Fi MAC.
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);

    ESP_ERROR_CHECK(esp_event_loop_create_default());
    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, NULL, NULL));

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    s_wifi_osi = *cfg.osi_funcs;
    s_orig_task_create_pinned = s_wifi_osi._task_create_pinned_to_core;
    s_orig_task_create = s_wifi_osi._task_create;
    s_wifi_osi._task_create_pinned_to_core = wifi_task_create_pinned_wrap;
    s_wifi_osi._task_create = wifi_task_create_wrap;
    cfg.osi_funcs = &s_wifi_osi;
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_get_mac(WIFI_IF_STA, s_sta_mac));

    const char *default_ssid = CONFIG_BLOOD_WIFI_SSID;
    const char *default_pass = CONFIG_BLOOD_WIFI_PASSWORD;
    if (default_ssid[0] != '\0') {
        wifi_config_t wcfg;
        memset(&wcfg, 0, sizeof(wcfg));
        strncpy((char *)wcfg.sta.ssid, default_ssid, sizeof(wcfg.sta.ssid) - 1);
        strncpy((char *)wcfg.sta.password, default_pass, sizeof(wcfg.sta.password) - 1);
        wcfg.sta.threshold.authmode = (default_pass[0] != '\0') ? WIFI_AUTH_WPA_WPA2_PSK : WIFI_AUTH_OPEN;
        wcfg.sta.sae_pwe_h2e = WPA3_SAE_PWE_BOTH;
        wcfg.sta.pmf_cfg.capable = true;
        wcfg.sta.pmf_cfg.required = false;
        ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wcfg));
        s_has_creds = true;
        s_auto_reconnect = true;
    }

    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));

    // Keep verbose Wi-Fi driver logs quiet so Blood's serial console stays clean.
    esp_log_level_set("*", ESP_LOG_WARN);
    esp_log_level_set(TAG, ESP_LOG_INFO);

    usb_serial_jtag_driver_config_t usb_cfg = {
        .rx_buffer_size = 1024,
        .tx_buffer_size = 2048,
    };
    ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&usb_cfg));

    // Enters Blood's pure Medium.Ethernet poll loop (does not return).
    blood_net_wifi_run();
}
