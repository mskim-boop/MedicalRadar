#include "wifi_raw.h"

#ifdef HRS_WIFI_RAW
#include <Arduino.h>
#include <Preferences.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <atomic>
#include <esp_heap_caps.h>
#include <esp_system.h>
#include <mbedtls/base64.h>
#include "wifi_route.h"

namespace {
constexpr char kNamespace[] = "hrs-raw-wifi";
constexpr char kConfigKey[] = "config-v1";
constexpr char kIdentity[] = "hrs-raw-v1";
constexpr size_t kHeaderLength = 11;
constexpr size_t kChunkLimit = 1000;  // Fits the existing 1024-byte wire limit.
constexpr uint32_t kFlushIdleMs = 4;
#ifndef HRS_WIFI_QUEUE_LENGTH
#define HRS_WIFI_QUEUE_LENGTH 24
#endif
constexpr size_t kQueueLength = HRS_WIFI_QUEUE_LENGTH;

struct Config {
  char ssid[33];
  char password[65];
  uint8_t address[4];
  uint8_t port[2];
  char key[65];
};
static_assert(sizeof(Config) == 169, "USB configuration format changed");

struct Chunk {
  // A queued chunk stores its connection generation where the wire magic goes.
  uint8_t bytes[kHeaderLength + kChunkLimit];
};

Config config{};
QueueHandle_t queue = nullptr;
TaskHandle_t txTask = nullptr;
std::atomic<bool> configured{false};
std::atomic<uint32_t> connection{0};  // Odd while a TLS session is active.
std::atomic<bool> queueFailed{false};
std::atomic<int> tlsError{0};
std::atomic<size_t> tlsFree{0};
std::atomic<size_t> tlsLargest{0};
WiFiRouteStats routeStats;
constexpr uint32_t kTlsHeap = MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT;
std::atomic<uint32_t> sentChunks{0};
std::atomic<uint32_t> sentBytes{0};
std::atomic<uint32_t> droppedChunks{0};
std::atomic<uint32_t> droppedBytes{0};
std::atomic<uint32_t> writeErrors{0};
std::atomic<uint32_t> idleCloses{0};
// Only the UART producer reads and modifies the accumulator.
Chunk pending{};
uint16_t pendingLength = 0;
uint32_t lastInput = 0;
uint32_t sequence = 0;

void putLittle32(uint8_t *dest, uint32_t value) {
  dest[0] = uint8_t(value);
  dest[1] = uint8_t(value >> 8);
  dest[2] = uint8_t(value >> 16);
  dest[3] = uint8_t(value >> 24);
}

uint32_t getLittle32(const uint8_t *data) {
  return uint32_t(data[0]) | (uint32_t(data[1]) << 8) |
         (uint32_t(data[2]) << 16) | (uint32_t(data[3]) << 24);
}

uint16_t payloadLength(const Chunk &chunk) {
  return uint16_t(chunk.bytes[5]) | (uint16_t(chunk.bytes[6]) << 8);
}

void flushPending(uint32_t generation) {
  if (!pendingLength) return;
  if ((generation & 1u) && generation == getLittle32(pending.bytes)) {
    pending.bytes[4] = 2;
    pending.bytes[5] = uint8_t(pendingLength);
    pending.bytes[6] = uint8_t(pendingLength >> 8);
    // Advance even on a full queue so the receiver can split the recording.
    putLittle32(pending.bytes + 7, sequence++);
    if (xQueueSend(queue, &pending, 0) != pdTRUE) {
      droppedChunks.fetch_add(1);
      droppedBytes.fetch_add(pendingLength);
    }
  }
  pendingLength = 0;
}

bool validConfig(const Config &value) {
  if (!value.ssid[0] || value.ssid[32] || value.password[64] || value.key[64] ||
      !(value.port[0] || value.port[1]) || !value.address[0] || value.address[0] >= 224) {
    return false;
  }
  for (size_t i = 0; i < 64; ++i) {
    const char ch = value.key[i];
    if (!((ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f'))) return false;
  }
  return true;
}

bool loadConfig() {
  Preferences preferences;
  return preferences.begin(kNamespace, true) &&
         preferences.getBytesLength(kConfigKey) == sizeof(config) &&
         preferences.getBytes(kConfigKey, &config, sizeof(config)) == sizeof(config) &&
         validConfig(config);
}

void sendRaw(void *) {
  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.setSleep(false);
  if (config.password[0]) WiFi.setMinSecurity(WIFI_AUTH_WPA2_PSK);
  WiFi.begin(config.ssid, config.password);
  const IPAddress address(config.address[0], config.address[1], config.address[2], config.address[3]);
  const uint16_t port = uint16_t(config.port[0]) | (uint16_t(config.port[1]) << 8);
  WiFiRoute route(config.ssid, config.password, address, routeStats);
  WiFiClientSecure client;
  client.setPreSharedKey(kIdentity, config.key);
  client.setHandshakeTimeout(3);
  int idle = 0;
  for (;;) {
    if (WiFi.status() != WL_CONNECTED) {
      route.offline();
      vTaskDelay(pdMS_TO_TICKS(2000));
      continue;
    }
    route.online();
    tlsFree.store(heap_caps_get_free_size(kTlsHeap));
    tlsLargest.store(heap_caps_get_largest_free_block(kTlsHeap));
    if (!client.connect(address, port, 3000)) {
      char error[64];
      tlsError.store(client.lastError(error, sizeof(error)));
      route.failed();
      vTaskDelay(pdMS_TO_TICKS(2000));
      continue;
    }
    tlsError.store(0);
    route.connected();
    // Reserve the radio queue after mbedTLS has allocated its record buffers.
    if (!queue) queue = xQueueCreate(kQueueLength, sizeof(Chunk));
    queueFailed.store(!queue);
    if (!queue) {
      client.stop();
      vTaskDelay(pdMS_TO_TICKS(2000));
      continue;
    }
    client.setTimeout(2);
    xQueueReset(queue);
    const uint32_t generation = connection.fetch_add(1) + 1;
    idle = 0;
    while (WiFi.status() == WL_CONNECTED) {
      Chunk chunk;
      if (xQueueReceive(queue, &chunk, pdMS_TO_TICKS(500)) == pdTRUE) {
        if (getLittle32(chunk.bytes) != generation) continue;
        idle = 0;
        memcpy(chunk.bytes, "R8BR", 4);
        const uint16_t size = payloadLength(chunk);
        const size_t total = kHeaderLength + size;
        if (client.write(chunk.bytes, total) != total) {
          writeErrors.fetch_add(1);
          break;
        }
        sentChunks.fetch_add(1);
        sentBytes.fetch_add(size);
      } else if (++idle >= 10) {
        idleCloses.fetch_add(1);
        break;
      }
    }
    connection.fetch_add(1);
    client.stop();
  }
}
}  // namespace

const char *wifiRawStart() {
  if (!loadConfig()) return "WIFI_RAW_UNCONFIGURED";
  if (xTaskCreatePinnedToCore(sendRaw, "hrs-raw-wifi", 8192, nullptr, 1, &txTask, 0) != pdPASS) {
    return "WIFI_RAW_TASK_FAILED";
  }
  configured.store(true);
  return "WIFI_RAW_STARTING";
}

const char *wifiRawConfigure(const char *encoded) {
  Config next{};
  size_t length = 0;
  const int result = mbedtls_base64_decode(reinterpret_cast<uint8_t *>(&next), sizeof(next),
      &length, reinterpret_cast<const uint8_t *>(encoded), strlen(encoded));
  if (result || length != sizeof(next) || !validConfig(next)) return "WIFI_RAW_BAD_CONFIG";
  Preferences preferences;
  if (!preferences.begin(kNamespace, false) ||
      preferences.putBytes(kConfigKey, &next, sizeof(next)) != sizeof(next)) {
    return "WIFI_RAW_CONFIG_FAILED";
  }
  return "WIFI_RAW_CONFIG_SAVED_REBOOT";
}

void wifiRawGap() {
  flushPending(connection.load());
  ++sequence;
}

void wifiRawStats(char *buffer, size_t length) {
  snprintf(buffer, length, "WIFI_RAW_STATS sent_chunks=%lu sent_bytes=%lu "
      "dropped_chunks=%lu dropped_bytes=%lu write_errors=%lu idle_closes=%lu "
      "reset=%d tx_stack_min=%lu",
      (unsigned long)sentChunks.load(), (unsigned long)sentBytes.load(),
      (unsigned long)droppedChunks.load(), (unsigned long)droppedBytes.load(),
      (unsigned long)writeErrors.load(), (unsigned long)idleCloses.load(),
      int(esp_reset_reason()), (unsigned long)(txTask ? uxTaskGetStackHighWaterMark(txTask) : 0));
}

void wifiRawDescribe(char *buffer, size_t length) {
  const bool active = configured.load();
  const bool online = active && WiFi.status() == WL_CONNECTED;
  const IPAddress ip = online ? WiFi.localIP() : IPAddress(0, 0, 0, 0);
  const IPAddress gateway = online ? WiFi.gatewayIP() : IPAddress(0, 0, 0, 0);
  const IPAddress destination(config.address[0], config.address[1], config.address[2], config.address[3]);
  wifi_ap_record_t ap{};
  if (online) esp_wifi_sta_get_ap_info(&ap);
  const auto *bssid = ap.bssid;
  snprintf(buffer, length, "WIFI_RAW_V1 configured=%u wifi=%u tls=%u ip=%u.%u.%u.%u "
      "free=%lu largest=%lu tls_free=%lu tls_largest=%lu tls_error=%d queue_failed=%u "
      "bssid=%02x:%02x:%02x:%02x:%02x:%02x gw=%u.%u.%u.%u onlink=%u aps=%u scan=%d switches=%u",
      unsigned(active), unsigned(online), unsigned(connection.load() & 1u),
      unsigned(ip[0]), unsigned(ip[1]), unsigned(ip[2]), unsigned(ip[3]),
      (unsigned long)heap_caps_get_free_size(kTlsHeap),
      (unsigned long)heap_caps_get_largest_free_block(kTlsHeap),
      (unsigned long)tlsFree.load(), (unsigned long)tlsLargest.load(),
      tlsError.load(), unsigned(queueFailed.load()),
      unsigned(bssid[0]), unsigned(bssid[1]), unsigned(bssid[2]),
      unsigned(bssid[3]), unsigned(bssid[4]), unsigned(bssid[5]),
      unsigned(gateway[0]), unsigned(gateway[1]), unsigned(gateway[2]), unsigned(gateway[3]),
      unsigned(online && wifiOnSubnet(destination)), routeStats.candidates.load(),
      routeStats.scanResult.load(), routeStats.switches.load());
}

void wifiRawEnqueue(const uint8_t *bytes, size_t length) {
  const uint32_t generation = connection.load();
  if (!(generation & 1u)) {
    pendingLength = 0;
    return;
  }
  if (pendingLength && generation != getLittle32(pending.bytes)) pendingLength = 0;
  while (length) {
    if (!pendingLength) putLittle32(pending.bytes, generation);
    const size_t copy = min(length, kChunkLimit - pendingLength);
    memcpy(pending.bytes + kHeaderLength + pendingLength, bytes, copy);
    pendingLength += copy;
    bytes += copy;
    length -= copy;
    if (pendingLength == kChunkLimit) flushPending(generation);
  }
  lastInput = millis();
}

void wifiRawFlushIdle() {
  if (pendingLength && millis() - lastInput >= kFlushIdleMs) {
    flushPending(connection.load());
  }
}
#endif
