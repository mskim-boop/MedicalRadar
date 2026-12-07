#pragma once

#include <WiFi.h>
#include <atomic>
#include <cstring>
#include <esp_wifi.h>

struct WiFiRouteStats {
  std::atomic<int> scanResult{-1};
  std::atomic<unsigned> candidates{0};
  std::atomic<unsigned> switches{0};
};

inline bool wifiOnSubnet(IPAddress destination) {
  const uint32_t mask = uint32_t(WiFi.subnetMask());
  return mask && ((uint32_t(destination) ^ uint32_t(WiFi.localIP())) & mask) == 0;
}

class WiFiRoute {
 public:
  WiFiRoute(const char *ssid, const char *password, IPAddress destination, WiFiRouteStats &stats)
      : ssid_(ssid), password_(password), destination_(destination), stats_(stats) {}

  void offline() {
    if (!pinned_) return;
    const uint32_t now = millis();
    if (!offlineSince_) offlineSince_ = now;
    if (now - offlineSince_ >= kAssociationTimeout) tryNext();
  }

  void online() { offlineSince_ = 0; }

  void failed() {
    // Authentication or heap failures on a usable subnet should not roam the radio.
    if (wifiOnSubnet(destination_)) {
      failures_ = 0;
      return;
    }
    if (++failures_ < kFailureLimit) return;
    failures_ = 0;
    if (pinned_) {
      tryNext();
      return;
    }
    const uint32_t now = millis();
    if (scanned_ && now - lastScan_ < kScanCooldown) return;
    scan();
    if (count_) tryNext();
  }

  void connected() { failures_ = 0; }

 private:
  struct AccessPoint {
    uint8_t bssid[6];
    int32_t channel;
  };

  static constexpr unsigned kFailureLimit = 3;
  static constexpr uint32_t kAssociationTimeout = 12000;
  static constexpr uint32_t kScanCooldown = 60000;
  static constexpr unsigned kAlternateLimit = 8;

  bool compatible(uint8_t auth) const {
    if (!password_[0]) return auth == WIFI_AUTH_OPEN;
    return auth == WIFI_AUTH_WPA2_PSK || auth == WIFI_AUTH_WPA_WPA2_PSK ||
           auth == WIFI_AUTH_WPA3_PSK || auth == WIFI_AUTH_WPA2_WPA3_PSK;
  }

  void scan() {
    wifi_ap_record_t current{};
    const bool haveCurrent = esp_wifi_sta_get_ap_info(&current) == ESP_OK;
    count_ = next_ = 0;
    unsigned matches = 0;
    constexpr bool synchronous = false;
    constexpr bool showHidden = false;
    constexpr bool passive = false;
    const int16_t found = WiFi.scanNetworks(synchronous, showHidden, passive, 120, 0, ssid_);
    for (int16_t i = 0; i < found && i <= UINT8_MAX; ++i) {
      String ssid;
      uint8_t auth, *bssid;
      int32_t rssi, channel;
      if (!WiFi.getNetworkInfo(uint8_t(i), ssid, auth, rssi, bssid, channel) ||
          ssid != ssid_ || !compatible(auth)) continue;
      ++matches;
      if (count_ == kAlternateLimit || (haveCurrent && !memcmp(current.bssid, bssid, 6))) continue;
      AccessPoint &ap = candidates_[count_++];
      memcpy(ap.bssid, bssid, sizeof(ap.bssid));
      ap.channel = channel;
    }
    WiFi.scanDelete();
    stats_.scanResult.store(found);
    stats_.candidates.store(matches);
    scanned_ = true;
    lastScan_ = millis();
  }

  void tryNext() {
    failures_ = 0;
    offlineSince_ = millis();
    pinned_ = next_ < count_;
    if (pinned_) {
      const auto &ap = candidates_[next_++];
      stats_.switches.fetch_add(1);
      WiFi.begin(ssid_, password_, ap.channel, ap.bssid, true);
    } else {
      // Restore the normal unpinned STA connection after one bounded sweep.
      WiFi.begin(ssid_, password_);
      lastScan_ = millis();
    }
  }

  const char *ssid_;
  const char *password_;
  const IPAddress destination_;
  WiFiRouteStats &stats_;
  AccessPoint candidates_[kAlternateLimit]{};
  unsigned count_ = 0;
  unsigned next_ = 0;
  unsigned failures_ = 0;
  uint32_t lastScan_ = 0;
  uint32_t offlineSince_ = 0;
  bool scanned_ = false;
  bool pinned_ = false;
};
