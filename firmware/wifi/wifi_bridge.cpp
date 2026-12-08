// COM3 Wi-Fi mode (app1): radar bridge over TLS-PSK.
//
// The on-device GUI-parity processor does not fit next to the Wi-Fi/TLS stack,
// so this image only starts the TI radar with the frozen sensor profile and
// forwards every complete TI packet to the PC as an R8BR channel-3 record
// (payload + CRC32), the same framing as the USB CAPTURE_RAW path. The PC runs
// the verified C++ engine. Commands arrive over USB or the TLS session.
//
// Provisioning follows wifiCode/README.md: WIFI_CONFIG:<base64 169-byte Config>
// over USB (SSID, password, PC IPv4, port, 64-hex PSK).
//
// Wireless update (A/B): both app slots hold this bridge. Over the TLS session
// the hub sends C:OTA_BEGIN <size> <sha256>, C:OTA_DATA <offset> <base64> (one
// 1 KiB chunk at a time, each acknowledged) and C:OTA_END; the image goes to
// the idle slot and the module reboots into it on trial. The trial image is
// kept only after it reconnects to the hub, receives a hub command and
// forwards 50 radar frames; otherwise (crash, no Wi-Fi, no hub within 120 s)
// the previous slot boots again. The bootloader rollback is used when the
// installed bootloader supports it, and the boot partition is pointed back at
// the previous slot first when it does not. The USB processing app is not kept
// on the module: flash it with a cable when USB mode is needed.
#include <Arduino.h>
#include <Preferences.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <driver/uart.h>
#include <esp_bt.h>
#include <esp_ota_ops.h>
#include <esp_wifi.h>
#include <freertos/stream_buffer.h>
#include <mbedtls/base64.h>
#include <mbedtls/sha256.h>
#include <nvs.h>
#include <atomic>
#include "../src/sensor_profile.h"

namespace {
constexpr uart_port_t cliPort = UART_NUM_1, dataPort = UART_NUM_2;
constexpr char kNamespace[] = "hrs-wifi", kConfigKey[] = "config-v1", kIdentity[] = "hrs-com3-v1";
constexpr size_t kMaxPacket = 16 * 1024, kSlotBytes = 11 + kMaxPacket + 4, kSlots = 4;
constexpr uint8_t kMagic[8] = {2, 1, 4, 3, 6, 5, 8, 7};
// The hub only sends images that contain this marker, so an update can never
// install firmware that cannot confirm itself or take the next update.
constexpr char kOtaMarker[] = "HRS_OTA_V1";
constexpr uint32_t kTrialMs = 120000, kConfirmFrames = 50;
#ifdef HRS_OTA_TEST_NO_CONFIRM
constexpr bool kConfirm = false;  // rollback test image only: never keeps itself
#else
constexpr bool kConfirm = true;
#endif
constexpr size_t kOtaChunk = 1024, kNetLine = 1600;

struct Config {
    char ssid[33];
    char password[65];
    uint8_t address[4];
    uint8_t port[2];
    char key[65];
};
static_assert(sizeof(Config) == 169, "same USB configuration format as wifiCode");

Config config{};
bool configured = false;
uint8_t *slots[kSlots];
uint16_t slotLength[kSlots];
QueueHandle_t freeSlots, sendSlots;
StreamBufferHandle_t inbound;
std::atomic<uint32_t> session{0};  // odd while TLS is up
std::atomic<uint32_t> sentFrames{0}, droppedFrames{0}, writeErrors{0}, radarFrames{0}, radarGaps{0}, uartOverflow{0};
std::atomic<int> tlsError{0};
uint32_t seq = 0, lastFrame = 0;
bool haveFrame = false, running = false, waiting = false;
int configIndex = 0;
uint32_t boot = 0, sentAt = 0;
char cliReply[384];
size_t cliReplySize = 0;
uint8_t packet[kMaxPacket];
size_t packetSize = 0;
char command[300];
size_t commandSize = 0;
char serialNo[16] = "";

// Wireless update: receiving side (loop task only).
esp_ota_handle_t otaHandle = 0;
const esp_partition_t *otaPart = nullptr;
bool otaActive = false;
uint32_t otaSize = 0, otaWritten = 0, otaSession = 0;
uint8_t otaDigest[32], otaChunk[kOtaChunk];
mbedtls_sha256_context otaSha;
// Trial of a freshly installed image.
enum class OtaState : uint8_t { None, Trial, Ok, RolledBack };
OtaState otaState = OtaState::None;
bool trialBySoftware = false, netCommandSeen = false;
const char *otaNames[] = {"none", "trial", "ok", "rolled_back"};

uint32_t crc32(const uint8_t *data, size_t n) {
    uint32_t crc = 0xffffffffu;
    while (n--) {
        crc ^= *data++;
        for (int k = 0; k < 8; ++k) crc = (crc >> 1) ^ (0xedb88320u & (0u - (crc & 1u)));
    }
    return ~crc;
}
uint32_t u32(const uint8_t *p) {
    return uint32_t(p[0]) | uint32_t(p[1]) << 8 | uint32_t(p[2]) << 16 | uint32_t(p[3]) << 24;
}

// Queue one R8BR record for the TLS sender; copy to USB too unless it is radar data.
void emit(uint8_t channel, const uint8_t *data, size_t size, bool crc = false) {
    const size_t wire = size + (crc ? 4 : 0);
    if (wire > kSlotBytes - 11) return;
    const uint32_t s = seq++;
    const uint8_t header[] = {'R','8','B','R', channel, uint8_t(wire), uint8_t(wire >> 8),
                              uint8_t(s), uint8_t(s >> 8), uint8_t(s >> 16), uint8_t(s >> 24)};
    if (channel != 3) {
        Serial.write(header, sizeof(header));
        Serial.write(data, size);
    }
    if (!(session.load() & 1u)) {
        if (channel == 3) droppedFrames.fetch_add(1);
        return;
    }
    uint8_t i;
    if (xQueueReceive(freeSlots, &i, 0) != pdTRUE) {
        if (channel == 3) droppedFrames.fetch_add(1);
        return;
    }
    memcpy(slots[i], header, sizeof(header));
    memcpy(slots[i] + 11, data, size);
    if (crc) {
        const uint32_t c = crc32(data, size);
        const uint8_t tail[] = {uint8_t(c), uint8_t(c >> 8), uint8_t(c >> 16), uint8_t(c >> 24)};
        memcpy(slots[i] + 11 + size, tail, 4);
    }
    slotLength[i] = uint16_t(11 + wire);
    xQueueSend(sendSlots, &i, 0);
}
void note(const char *msg) { emit(0, reinterpret_cast<const uint8_t *>(msg), strlen(msg)); }
void reply(const char *cmd, const char *line, bool ok) {
    char out[520];
    const int n = snprintf(out, sizeof(out), "%s\r\n%s\n%s\nmmwDemo:/>\n", cmd, line, ok ? "Done" : "Error -1");
    if (n > 0 && size_t(n) < sizeof(out)) emit(1, reinterpret_cast<const uint8_t *>(out), size_t(n));
}

bool validConfig(const Config &v) {
    if (!v.ssid[0] || v.ssid[32] || v.password[64] || v.key[64] || !(v.port[0] || v.port[1]) ||
        !v.address[0] || v.address[0] >= 224) return false;
    for (size_t i = 0; i < 64; ++i) {
        const char c = v.key[i];
        if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) return false;
    }
    return true;
}
bool loadConfig() {
    Preferences p;
    return p.begin(kNamespace, true) && p.getBytesLength(kConfigKey) == sizeof(config) &&
           p.getBytes(kConfigKey, &config, sizeof(config)) == sizeof(config) && validConfig(config);
}
void loadSerial() {
    nvs_handle_t h;
    size_t len = sizeof(serialNo);
    bool ok = false;
    if (nvs_open("hrs_id", NVS_READONLY, &h) == ESP_OK) {
        ok = nvs_get_str(h, "serial", serialNo, &len) == ESP_OK;
        nvs_close(h);
    }
    if (!ok) {
        const uint64_t mac = ESP.getEfuseMac();
        snprintf(serialNo, sizeof(serialNo), "HRS-%02X%02X%02X", unsigned((mac >> 24) & 0xff),
                 unsigned((mac >> 32) & 0xff), unsigned((mac >> 40) & 0xff));
    }
}

uint8_t loadFallCode() {
    nvs_handle_t h;
    uint8_t code = 0;
    if (nvs_open("hrs_alarm", NVS_READONLY, &h) == ESP_OK) {
        if (nvs_get_u8(h, "fall_code", &code) != ESP_OK) code = 0;
        nvs_close(h);
    }
    return code;
}
bool storeNvs(const char *ns, const char *key, const char *text, int code) {
    nvs_handle_t h;
    if (nvs_open(ns, NVS_READWRITE, &h) != ESP_OK) return false;
    esp_err_t status = text ? nvs_set_str(h, key, text) : nvs_set_u8(h, key, uint8_t(code));
    if (status == ESP_OK) status = nvs_commit(h);
    nvs_close(h);
    return status == ESP_OK;
}
bool validSerial(const char *s) {
    if (strlen(s) != 13 || strncmp(s, "HRS-", 4) || s[8] != '-') return false;
    for (int i : {4, 5, 6, 7, 9, 10, 11, 12})
        if (s[i] < '0' || s[i] > '9') return false;
    return true;
}

int slotIndex(const esp_partition_t *p) { return p ? int(p->subtype) - int(ESP_PARTITION_SUBTYPE_APP_OTA_MIN) : -1; }
int loadOtaTarget() {
    nvs_handle_t h;
    uint8_t v = 0xff;
    if (nvs_open("hrs_ota", NVS_READONLY, &h) == ESP_OK) {
        if (nvs_get_u8(h, "target", &v) != ESP_OK) v = 0xff;
        nvs_close(h);
    }
    return v == 0xff ? -1 : int(v);
}
void clearOtaTarget() {
    nvs_handle_t h;
    if (nvs_open("hrs_ota", NVS_READWRITE, &h) != ESP_OK) return;
    nvs_erase_key(h, "target");
    nvs_commit(h);
    nvs_close(h);
}

// Runs first in setup(): decide whether this boot is the trial of a new image.
void otaBoot() {
    const esp_partition_t *running = esp_ota_get_running_partition();
    esp_ota_img_states_t state = ESP_OTA_IMG_UNDEFINED;
    esp_ota_get_state_partition(running, &state);
    const int target = loadOtaTarget();
    if (target >= 0 && target == slotIndex(running)) {
        otaState = OtaState::Trial;
        trialBySoftware = state != ESP_OTA_IMG_PENDING_VERIFY;
        // Without bootloader rollback, any reset from here on returns to the previous image.
        if (trialBySoftware) esp_ota_set_boot_partition(esp_ota_get_next_update_partition(nullptr));
        return;
    }
    if (target >= 0) {
        otaState = OtaState::RolledBack;
        clearOtaTarget();
    }
    if (state == ESP_OTA_IMG_PENDING_VERIFY) esp_ota_mark_app_valid_cancel_rollback();
}
void otaTrialStep() {
    if (otaState != OtaState::Trial) return;
    if (kConfirm && (session.load() & 1u) && netCommandSeen && sentFrames.load() >= kConfirmFrames) {
        const esp_err_t r = trialBySoftware ? esp_ota_set_boot_partition(esp_ota_get_running_partition())
                                            : esp_ota_mark_app_valid_cancel_rollback();
        if (r == ESP_OK) {
            clearOtaTarget();
            otaState = OtaState::Ok;
            char msg[48];
            snprintf(msg, sizeof(msg), "OTA_CONFIRMED part=app%d", slotIndex(esp_ota_get_running_partition()));
            note(msg);
        }
    } else if (millis() > kTrialMs) {
        if (!trialBySoftware) esp_ota_mark_app_invalid_rollback_and_reboot();
        esp_restart();  // the boot partition already points at the previous image
    }
}

void otaStop() {
    if (otaActive) esp_ota_abort(otaHandle);
    if (otaActive) mbedtls_sha256_free(&otaSha);
    otaActive = false;
    otaHandle = 0;
}
bool hexDigest(const char *s, uint8_t *out) {
    for (int i = 0; i < 32; ++i) {
        unsigned v;
        if (!isxdigit(uint8_t(s[2 * i])) || !isxdigit(uint8_t(s[2 * i + 1])) || sscanf(s + 2 * i, "%2x", &v) != 1)
            return false;
        out[i] = uint8_t(v);
    }
    return s[64] == 0;
}
void otaCommand(const char *s) {
    char line[64];
    if (!strncmp(s, "C:OTA_BEGIN ", 12)) {
        otaStop();
        const esp_partition_t *next = esp_ota_get_next_update_partition(nullptr);
        char *end = nullptr;
        const unsigned long size = strtoul(s + 12, &end, 10);
        if (otaState == OtaState::Trial) return reply("OTA_BEGIN", "OTA_TRIAL_PENDING", false);
        if (!next || !end || *end != ' ' || !size || size > next->size || !hexDigest(end + 1, otaDigest))
            return reply("OTA_BEGIN", "OTA_BAD_REQUEST", false);
        if (esp_ota_begin(next, OTA_WITH_SEQUENTIAL_WRITES, &otaHandle) != ESP_OK)
            return reply("OTA_BEGIN", "OTA_BEGIN_FAILED", false);
        mbedtls_sha256_init(&otaSha);
        mbedtls_sha256_starts(&otaSha, 0);
        otaActive = true;
        otaPart = next;
        otaSize = size;
        otaWritten = 0;
        otaSession = session.load();
        snprintf(line, sizeof(line), "OTA_READY part=app%d", slotIndex(next));
        reply("OTA_BEGIN", line, true);
    } else if (!strncmp(s, "C:OTA_DATA ", 11)) {
        char *end = nullptr;
        const unsigned long offset = strtoul(s + 11, &end, 10);
        size_t n = 0;
        if (!otaActive) return reply("OTA_DATA", "OTA_NOT_STARTED", false);
        if (!end || *end != ' ' || offset != otaWritten) {
            snprintf(line, sizeof(line), "OTA_OFFSET expected=%lu", (unsigned long)otaWritten);
            return reply("OTA_DATA", line, false);
        }
        if (mbedtls_base64_decode(otaChunk, sizeof(otaChunk), &n, reinterpret_cast<const uint8_t *>(end + 1),
                                  strlen(end + 1)) || !n || otaWritten + n > otaSize) {
            otaStop();
            return reply("OTA_DATA", "OTA_BAD_CHUNK", false);
        }
        if (esp_ota_write(otaHandle, otaChunk, n) != ESP_OK) {
            otaStop();
            return reply("OTA_DATA", "OTA_WRITE_FAILED", false);
        }
        mbedtls_sha256_update(&otaSha, otaChunk, n);
        otaWritten += n;
        snprintf(line, sizeof(line), "OTA_OK %lu", (unsigned long)otaWritten);
        reply("OTA_DATA", line, true);
    } else if (!strcmp(s, "C:OTA_END")) {
        uint8_t digest[32];
        if (!otaActive || otaWritten != otaSize) {
            otaStop();
            return reply("OTA_END", "OTA_INCOMPLETE", false);
        }
        mbedtls_sha256_finish(&otaSha, digest);
        mbedtls_sha256_free(&otaSha);
        otaActive = false;
        if (memcmp(digest, otaDigest, sizeof(digest))) {
            esp_ota_abort(otaHandle);
            return reply("OTA_END", "OTA_SHA_MISMATCH", false);
        }
        if (esp_ota_end(otaHandle) != ESP_OK) return reply("OTA_END", "OTA_IMAGE_INVALID", false);
        if (!storeNvs("hrs_ota", "target", nullptr, slotIndex(otaPart))) return reply("OTA_END", "STORE_FAILED", false);
        if (esp_ota_set_boot_partition(otaPart) != ESP_OK) {
            clearOtaTarget();
            return reply("OTA_END", "BOOT_SWITCH_FAILED", false);
        }
        snprintf(line, sizeof(line), "OTA_REBOOT part=app%d", slotIndex(otaPart));
        reply("OTA_END", line, true);
        const uint32_t start = millis();
        while (uxQueueMessagesWaiting(sendSlots) && millis() - start < 2000) delay(10);
        delay(300);
        esp_restart();
    } else if (!strcmp(s, "C:OTA_ABORT")) {
        otaStop();
        reply("OTA_ABORT", "OTA_ABORTED", true);
    }
}

void sender(void *) {
    WiFi.persistent(false);
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.setSleep(false);
    if (config.password[0]) WiFi.setMinSecurity(WIFI_AUTH_WPA2_PSK);
    WiFi.begin(config.ssid, config.password);
    const IPAddress address(config.address[0], config.address[1], config.address[2], config.address[3]);
    const uint16_t port = uint16_t(config.port[0]) | uint16_t(config.port[1]) << 8;
    WiFiClientSecure client;
    client.setPreSharedKey(kIdentity, config.key);
    client.setHandshakeTimeout(5);
    for (;;) {
        if (WiFi.status() != WL_CONNECTED || !client.connect(address, port, 4000)) {
            if (WiFi.status() == WL_CONNECTED) {
                char error[64];
                tlsError.store(client.lastError(error, sizeof(error)));
            }
            vTaskDelay(pdMS_TO_TICKS(2000));
            continue;
        }
        tlsError.store(0);
        client.setTimeout(3);
        uint8_t i;
        while (xQueueReceive(sendSlots, &i, 0) == pdTRUE) xQueueSend(freeSlots, &i, 0);
        session.fetch_add(1);  // odd: connected
        while (client.connected() && WiFi.status() == WL_CONNECTED) {
            if (xQueueReceive(sendSlots, &i, pdMS_TO_TICKS(20)) == pdTRUE) {
                const size_t n = slotLength[i];
                const bool ok = client.write(slots[i], n) == n;
                if (ok && slots[i][4] == 3) sentFrames.fetch_add(1);
                xQueueSend(freeSlots, &i, 0);
                if (!ok) {
                    writeErrors.fetch_add(1);
                    break;
                }
            }
            uint8_t in[128];
            int avail;
            while ((avail = client.available()) > 0) {
                const int n = client.read(in, std::min<int>(avail, sizeof(in)));
                if (n <= 0) break;
                xStreamBufferSend(inbound, in, size_t(n), pdMS_TO_TICKS(1000));
            }
        }
        session.fetch_add(1);  // even: disconnected
        client.stop();
        while (xQueueReceive(sendSlots, &i, 0) == pdTRUE) xQueueSend(freeSlots, &i, 0);
    }
}

bool startUart(uart_port_t port, int baud, int tx, int rx, int bytes) {
    uart_config_t cfg{};
    cfg.baud_rate = baud;
    cfg.data_bits = UART_DATA_8_BITS;
    cfg.parity = UART_PARITY_DISABLE;
    cfg.stop_bits = UART_STOP_BITS_1;
    cfg.flow_ctrl = UART_HW_FLOWCTRL_DISABLE;
    cfg.source_clk = UART_SCLK_APB;
    return uart_param_config(port, &cfg) == ESP_OK && uart_set_pin(port, tx, rx, -1, -1) == ESP_OK &&
           uart_driver_install(port, bytes, 0, 0, nullptr, 0) == ESP_OK;
}
void resetRadar() {
    running = waiting = false;
    packetSize = 0;
    haveFrame = false;
    for (unsigned pin : {21u, 32u, 5u}) {
        pinMode(pin, OUTPUT);
        digitalWrite(pin, LOW);
    }
    delay(30);
    digitalWrite(32, HIGH);
    delay(30);
    digitalWrite(21, HIGH);
    delay(30);
    uart_flush_input(cliPort);
    uart_flush_input(dataPort);
    boot = millis();
    configIndex = 0;
    cliReplySize = 0;
}
void autoConfig() {
    if (configIndex >= SENSOR_PROFILE_COUNT || millis() - boot < 2500) return;
    if (waiting) {
        if (millis() - sentAt > 7000) {
            configIndex = SENSOR_PROFILE_COUNT;
            waiting = false;
            note("PRODUCT_AUTOSTART_FAILED");
        }
        return;
    }
    const char *line = SENSOR_PROFILE[configIndex];
    uart_write_bytes(cliPort, line, strlen(line));
    uart_write_bytes(cliPort, "\r\n", 2);
    sentAt = millis();
    waiting = true;
    cliReplySize = 0;
}
void pumpCli() {
    uint8_t chunk[128];
    int n;
    while ((n = uart_read_bytes(cliPort, chunk, sizeof(chunk), 0)) > 0) {
        if (!waiting) continue;
        for (int i = 0; i < n; ++i) {
            if (cliReplySize == sizeof(cliReply)) {
                memmove(cliReply, cliReply + cliReplySize - 8, 8);
                cliReplySize = 8;
            }
            cliReply[cliReplySize++] = char(chunk[i]);
            if (cliReplySize >= 4 && !memcmp(cliReply + cliReplySize - 4, "Done", 4)) {
                waiting = false;
                if (++configIndex >= SENSOR_PROFILE_COUNT) {
                    running = true;
                    note("RADAR_RUN");
                }
                break;
            }
        }
    }
}
// Assemble TI packets: sync on the magic word, length from the header.
void pumpData() {
    if (otaActive) {  // flash writes stall the UART; radar data is dropped during an update
        uint8_t junk[256];
        while (uart_read_bytes(dataPort, junk, sizeof(junk), 0) > 0) {}
        packetSize = 0;
        haveFrame = false;
        return;
    }
    size_t buffered = 0;
    uart_get_buffered_data_len(dataPort, &buffered);
    if (buffered > 15 * 1024) uartOverflow.fetch_add(1);
    for (;;) {
        size_t want = packetSize < 40 ? 40 - packetSize : u32(packet + 12) - packetSize;
        const int n = uart_read_bytes(dataPort, packet + packetSize, want, 0);
        if (n <= 0) return;
        packetSize += size_t(n);
        if (packetSize >= 8 && memcmp(packet, kMagic, 8)) {
            const uint8_t *hit = static_cast<const uint8_t *>(memchr(packet + 1, kMagic[0], packetSize - 1));
            size_t keep = hit ? size_t(packet + packetSize - hit) : 0;
            memmove(packet, packet + packetSize - keep, keep);
            packetSize = keep;
            continue;
        }
        if (packetSize == 40) {
            const uint32_t total = u32(packet + 12);
            if (total < 40 || total > kMaxPacket || u32(packet + 32) > 16) {
                memmove(packet, packet + 1, --packetSize);
                continue;
            }
        }
        if (packetSize >= 40 && packetSize == u32(packet + 12)) {
            const uint32_t frame = u32(packet + 20);
            if (haveFrame && frame - lastFrame != 1) radarGaps.fetch_add(1);
            lastFrame = frame;
            haveFrame = true;
            radarFrames.fetch_add(1);
            emit(3, packet, packetSize, true);
            packetSize = 0;
        }
    }
}

void commandLine(const char *s, bool usb) {
    if (!usb && *s) netCommandSeen = true;
    if (!usb && !strncmp(s, "C:OTA_", 6)) {
        otaCommand(s);
    } else if (!strcmp(s, "PING")) {
        note("PONG");
    } else if (!strcmp(s, "RESET_RUN")) {
        resetRadar();
        note("VENDOR_RUN_RESET");
    } else if (usb && !strncmp(s, "WIFI_CONFIG:", 12)) {
        Config next{};
        size_t length = 0;
        const int r = mbedtls_base64_decode(reinterpret_cast<uint8_t *>(&next), sizeof(next), &length,
                                            reinterpret_cast<const uint8_t *>(s + 12), strlen(s + 12));
        Preferences p;
        if (r || length != sizeof(next) || !validConfig(next)) note("WIFI_BAD_CONFIG");
        else if (!p.begin(kNamespace, false) || p.putBytes(kConfigKey, &next, sizeof(next)) != sizeof(next))
            note("WIFI_CONFIG_FAILED");
        else {
            note("WIFI_CONFIG_SAVED_REBOOT");
            Serial.flush();
            delay(500);
            esp_restart();
        }
    } else if (!strcmp(s, "C:BOOT_USB_MODE")) {
        // Both slots hold this bridge since wireless updates (A/B); USB mode needs a cable flash.
        reply("BOOT_USB_MODE", "USB_MODE_NEEDS_CABLE_FLASH", false);
    } else if (!strncmp(s, "C:SET_SERIAL ", 13)) {
        if (!validSerial(s + 13)) reply(s + 2, "INVALID_SERIAL", false);
        else if (!storeNvs("hrs_id", "serial", s + 13, 0)) reply(s + 2, "STORE_FAILED", false);
        else {
            strcpy(serialNo, s + 13);
            reply(s + 2, serialNo, true);
        }
    } else if (!strncmp(s, "C:SET_FALL ", 11)) {
        // Mirror of the PC engine latch so the USB app resumes the same state.
        const int code = atoi(s + 11);
        if (s[11] < '0' || s[11] > '5' || s[12]) reply(s + 2, "INVALID_FALL", false);
        else reply(s + 2, storeNvs("hrs_alarm", "fall_code", nullptr, code) ? "FALL_SAVED" : "STORE_FAILED",
                   true);
    } else if (!strcmp(s, "C:serialStatus")) {
        const uint64_t mac = ESP.getEfuseMac();
        char info[200], build[9] = "";
        esp_ota_get_app_elf_sha256(build, sizeof(build));
        snprintf(info, sizeof(info),
                 "serial=%s provisional=%d time=host fall=%u mac=%02X%02X%02X%02X%02X%02X part=app%d ota=%s "
                 "build=%s proto=%s",
                 serialNo, int(strlen(serialNo) != 13), unsigned(loadFallCode()), unsigned(mac & 0xff), unsigned((mac >> 8) & 0xff),
                 unsigned((mac >> 16) & 0xff), unsigned((mac >> 24) & 0xff), unsigned((mac >> 32) & 0xff),
                 unsigned((mac >> 40) & 0xff), slotIndex(esp_ota_get_running_partition()),
                 otaNames[int(otaState)], build, kOtaMarker);
        reply("serialStatus", info, true);
    } else if (!strcmp(s, "C:profileStatus") || !strcmp(s, "C:WIFI_STATUS")) {
        const bool online = configured && WiFi.status() == WL_CONNECTED;
        const IPAddress ip = online ? WiFi.localIP() : IPAddress(0, 0, 0, 0);
        char info[360];
        snprintf(info, sizeof(info),
                 "HRS_WIFI1 state=%s radar=%s frames=%lu gaps=%lu uart_overflow=%lu sent=%lu dropped=%lu "
                 "write_errors=%lu configured=%d wifi=%d tls=%d ip=%u.%u.%u.%u rssi=%d tls_error=%d "
                 "dram_free=%u dram_min=%u",
                 configured ? "BRIDGE" : "WIFI_UNCONFIGURED", running ? "RUN" : "WAIT",
                 (unsigned long)radarFrames.load(), (unsigned long)radarGaps.load(),
                 (unsigned long)uartOverflow.load(), (unsigned long)sentFrames.load(),
                 (unsigned long)droppedFrames.load(), (unsigned long)writeErrors.load(), int(configured),
                 int(online), int(session.load() & 1u), unsigned(ip[0]), unsigned(ip[1]), unsigned(ip[2]),
                 unsigned(ip[3]), online ? int(WiFi.RSSI()) : 0, tlsError.load(),
                 unsigned(heap_caps_get_free_size(MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL)),
                 unsigned(heap_caps_get_minimum_free_size(MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL)));
        reply(s + 2, info, true);
    } else if (*s) {
        reply("unsupported", "WIFI_BRIDGE", false);
    }
}
void feed(char c, bool usb, char *buf, size_t &size, size_t cap) {
    if (c == '\r') return;
    if (c == '\n') {
        buf[size] = 0;
        commandLine(buf, usb);
        size = 0;
    } else if (size < cap - 1) {
        buf[size++] = c;
    } else {
        size = 0;
    }
}
char netCommand[kNetLine];
size_t netCommandSize = 0;
} // namespace

// Arduino marks a new image valid at boot unless told otherwise; otaBoot() decides.
extern "C" bool verifyRollbackLater() { return true; }

void setup() {
    esp_bt_mem_release(ESP_BT_MODE_BTDM);
    Serial.setRxBufferSize(1024);
    Serial.begin(921600);
    otaBoot();
    freeSlots = xQueueCreate(kSlots, 1);
    sendSlots = xQueueCreate(kSlots, 1);
    inbound = xStreamBufferCreate(4096, 1);
    for (uint8_t i = 0; i < kSlots; ++i) {
        slots[i] = static_cast<uint8_t *>(malloc(kSlotBytes));
        if (slots[i]) xQueueSend(freeSlots, &i, 0);
    }
    loadSerial();
    configured = loadConfig();
    const bool uart = startUart(cliPort, 115200, 10, 9, 1024) &&
                      startUart(dataPort, 921600, -1, 18, 16 * 1024);
    if (configured) xTaskCreatePinnedToCore(sender, "hrs-wifi-tx", 8192, nullptr, 2, nullptr, 0);
    char banner[96];
    snprintf(banner, sizeof(banner), "HRS_WIFI_BRIDGE %s serial=%s ota=%s", !uart ? "UART_INIT_FAILED" :
             configured ? "READY" : "WIFI_UNCONFIGURED", serialNo, otaNames[int(otaState)]);
    note(banner);
    if (uart) resetRadar();
}

void loop() {
    pumpCli();
    autoConfig();
    pumpData();
    while (Serial.available()) feed(char(Serial.read()), true, command, commandSize, sizeof(command));
    char c;
    while (xStreamBufferReceive(inbound, &c, 1, 0) == 1) feed(c, false, netCommand, netCommandSize, sizeof(netCommand));
    if (otaActive && session.load() != otaSession) otaStop();  // the hub went away mid-update
    otaTrialStep();
    delay(1);
}
