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
//
// Wi-Fi networks: the module keeps up to three networks (SSID + password) and
// moves to the next one when a network gives no hub session for a while, so a
// backup network can be added before the hospital changes its Wi-Fi. The hub
// sends a new list as C:WIFI_NETS <id> <count> {<ssid b64> <password>}...
// (password: base64, "-" for an open network, "*" to keep the password this
// module already has for that SSID). The module reboots with the new list on
// trial and keeps it only after it reaches the hub again within 120 s;
// otherwise it reboots with the previous list. C:WIFI_SCAN lists the networks the module sees
// (strongest first, one line: WIFI_SCAN n=<k> {s=<ssid b64>,r=<dBm>,c=<channel>,a=<0 open|1 secured>}...).
// C:HUB_ADDR <a.b.c.d> <port> moves the module to another hub address the same way: it reboots with
// the new address on trial, keeps it once a hub there has talked to it within 120 s, and goes back to
// the previous address otherwise. C:WIFI_STATUS reports the list
// id, the trial outcome, the network in use and its signal.
#include <Arduino.h>
#include <Preferences.h>
#include <WiFi.h>
#include <WiFiUdp.h>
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
constexpr char kNetsKey[] = "nets-v1", kNextKey[] = "nets-next", kNetTrialKey[] = "nets-trial",
               kNetLastKey[] = "nets-last";
constexpr size_t kMaxNets = 3;
constexpr char kHubKey[] = "hub-v1", kHubNextKey[] = "hub-next", kHubTrialKey[] = "hub-trial",
               kHubLastKey[] = "hub-last";
// Move to the next network after this long without Wi-Fi, or without a hub session on Wi-Fi.
constexpr uint32_t kNetNoWifiMs = 20000, kNetNoHubMs = 60000;
// Hub discovery: after this long on Wi-Fi without reaching the hub address, ask the local network
// (UDP broadcast "MRHUB?" to kDiscoverPort) where a hub is, at most every kDiscoverEveryMs. The reply
// "MRHUB <port>" names the module port; the hub is the sender. Only a hub holding the module key can
// finish the TLS-PSK handshake, so a wrong answer costs one failed connect and nothing else.
constexpr uint16_t kDiscoverPort = 55012;
constexpr uint32_t kDiscoverAfterMs = 15000, kDiscoverEveryMs = 10000, kDiscoverWaitMs = 1500;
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

struct Net {
    char ssid[33];
    char password[65];  // empty: open network
};
struct Nets {
    char id[9];         // set by the hub ("" for the USB-provisioned network)
    uint8_t count;
    Net net[kMaxNets];
};
Nets nets{};                         // networks in use
std::atomic<int> netIndex{0};        // the one the sender uses now
// Outcome of the last list change: none, trial (this boot), confirmed, reverted.
enum class NetState : uint8_t { None, Trial, Confirmed, Reverted };
NetState netState = NetState::None;
char netFailed[9] = "";              // id of the last list that could not reach the hub
const char *netNames[] = {"none", "trial", "confirmed", "reverted"};
struct Hub {
    uint8_t address[4];
    uint8_t port[2];  // little endian, as in Config
};
Hub hub{};                           // hub address in use
NetState hubState = NetState::None;  // outcome of the last address change
char hubFailed[24] = "";             // address that could not be reached ("a.b.c.d:port")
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
// Radar data UART speeds to try (921600 on most boards, 1843200 on HRS-R8A-E), see dataBaudStep.
constexpr int kDataBauds[] = {921600, 1843200};
constexpr uint32_t kBaudTryMs = 1500;
int dataBaud = 0;  // index into kDataBauds
uint32_t baudSince = 0;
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
    char out[900];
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
bool validNets(const Nets &v) {
    if (v.count < 1 || v.count > kMaxNets || v.id[8]) return false;
    for (uint8_t i = 0; i < v.count; ++i) {
        const Net &n = v.net[i];
        const size_t pw = strnlen(n.password, sizeof(n.password));
        if (!n.ssid[0] || n.ssid[32] || pw == sizeof(n.password) || (pw && (pw < 8 || pw > 64))) return false;
    }
    return true;
}
bool readNets(Preferences &p, const char *key, Nets &out) {
    return p.getBytesLength(key) == sizeof(Nets) && p.getBytes(key, &out, sizeof(Nets)) == sizeof(Nets) &&
           validNets(out);
}
// The list to use this boot: a pending list on its first boot (trial), else the kept one,
// else the network provisioned over USB.
void loadNets() {
    Nets kept{};
    kept.count = 1;
    memcpy(kept.net[0].ssid, config.ssid, sizeof(kept.net[0].ssid));
    memcpy(kept.net[0].password, config.password, sizeof(kept.net[0].password));
    Preferences p;
    if (!p.begin(kNamespace, false)) {
        nets = kept;
        return;
    }
    Nets stored{}, next{};
    if (readNets(p, kNetsKey, stored)) kept = stored;
    const uint8_t trial = p.getUChar(kNetTrialKey, 0);
    const bool haveNext = readNets(p, kNextKey, next);
    if (haveNext && trial == 1) {
        p.putUChar(kNetTrialKey, 2);  // a reset during the trial returns to the kept list
        nets = next;
        netState = NetState::Trial;
        return;
    }
    if (haveNext || trial) {
        if (haveNext) memcpy(netFailed, next.id, sizeof(netFailed));
        p.remove(kNextKey);
        p.remove(kNetTrialKey);
        p.putString(kNetLastKey, netFailed[0] ? netFailed : "-");
    }
    nets = kept;
    const String last = p.getString(kNetLastKey, "");
    if (last.length() && last != "ok") {
        netState = NetState::Reverted;
        if (last != "-") strlcpy(netFailed, last.c_str(), sizeof(netFailed));
    } else if (last == "ok") {
        netState = NetState::Confirmed;
    }
}
bool validHub(const Hub &h) { return h.address[0] && h.address[0] < 224 && (h.port[0] || h.port[1]); }
uint16_t hubPort(const Hub &h) { return uint16_t(h.port[0]) | uint16_t(h.port[1]) << 8; }
void hubText(const Hub &h, char *out, size_t size) {
    snprintf(out, size, "%u.%u.%u.%u:%u", h.address[0], h.address[1], h.address[2], h.address[3], hubPort(h));
}
bool readHub(Preferences &p, const char *key, Hub &out) {
    return p.getBytesLength(key) == sizeof(Hub) && p.getBytes(key, &out, sizeof(Hub)) == sizeof(Hub) &&
           validHub(out);
}
// The hub address to use this boot: a pending one on its first boot (trial), else the kept one, else
// the address provisioned over USB.
void loadHub() {
    memcpy(hub.address, config.address, sizeof(hub.address));
    memcpy(hub.port, config.port, sizeof(hub.port));
    Preferences p;
    if (!p.begin(kNamespace, false)) return;
    Hub stored{}, next{};
    if (readHub(p, kHubKey, stored)) hub = stored;
    const uint8_t trial = p.getUChar(kHubTrialKey, 0);
    const bool haveNext = readHub(p, kHubNextKey, next);
    if (haveNext && trial == 1) {
        p.putUChar(kHubTrialKey, 2);  // a reset during the trial returns to the kept address
        hub = next;
        hubState = NetState::Trial;
        return;
    }
    if (haveNext || trial) {
        if (haveNext) hubText(next, hubFailed, sizeof(hubFailed));
        p.remove(kHubNextKey);
        p.remove(kHubTrialKey);
        p.putString(kHubLastKey, hubFailed[0] ? hubFailed : "-");
    }
    const String last = p.getString(kHubLastKey, "");
    if (last == "ok") {
        hubState = NetState::Confirmed;
    } else if (last.length()) {
        hubState = NetState::Reverted;
        if (last != "-") strlcpy(hubFailed, last.c_str(), sizeof(hubFailed));
    }
}
// Keep the trial address once a hub there has sent a command; give it up after kTrialMs.
void hubTrialStep() {
    if (hubState != NetState::Trial) return;
    if ((session.load() & 1u) && netCommandSeen) {
        Preferences p;
        if (!p.begin(kNamespace, false)) return;
        p.remove(kHubNextKey);
        if (p.putBytes(kHubKey, &hub, sizeof(hub)) == sizeof(hub)) {
            p.remove(kHubTrialKey);
            p.putString(kHubLastKey, "ok");
            hubState = NetState::Confirmed;
            char text[24], msg[48];
            hubText(hub, text, sizeof(text));
            snprintf(msg, sizeof(msg), "HUB_ADDR_CONFIRMED hub=%s", text);
            note(msg);
        }
    } else if (millis() > kTrialMs) {
        Preferences p;
        if (p.begin(kNamespace, false)) {
            char text[24];
            hubText(hub, text, sizeof(text));
            p.remove(kHubNextKey);
            p.remove(kHubTrialKey);
            p.putString(kHubLastKey, text);
        }
        esp_restart();
    }
}
// Keep the trial list once the hub has been reached with it; give it up after kTrialMs.
void netTrialStep() {
    if (netState != NetState::Trial) return;
    if ((session.load() & 1u) && netCommandSeen) {
        Preferences p;
        if (!p.begin(kNamespace, false)) return;
        p.remove(kNextKey);  // the list is in RAM: room for it before it is written again
        if (p.putBytes(kNetsKey, &nets, sizeof(nets)) == sizeof(nets)) {
            p.remove(kNetTrialKey);
            p.putString(kNetLastKey, "ok");
            netState = NetState::Confirmed;
            char msg[48];
            snprintf(msg, sizeof(msg), "WIFI_NETS_CONFIRMED id=%s", nets.id);
            note(msg);
        }
    } else if (millis() > kTrialMs) {
        Preferences p;
        if (p.begin(kNamespace, false)) {
            p.remove(kNextKey);
            p.remove(kNetTrialKey);
            p.putString(kNetLastKey, nets.id[0] ? nets.id : "-");
        }
        esp_restart();
    }
}
// Store a pending list; when the NVS is full, drop the Wi-Fi driver's own copy of the last network
// (namespace nvs.net80211: unused here since WiFi.persistent(false), rebuilt by firmware that wants it)
// and try once more. Settings of other firmware (eeprom, bedfall, ...) are left alone.
bool storeNext(const Nets &next) {
    for (int attempt = 0; attempt < 2; ++attempt) {
        {
            Preferences p;
            if (p.begin(kNamespace, false) && p.putBytes(kNextKey, &next, sizeof(next)) == sizeof(next) &&
                p.putUChar(kNetTrialKey, 1))
                return true;
            p.remove(kNextKey);
            p.remove(kNetTrialKey);
        }
        nvs_handle_t h;
        if (attempt || nvs_open("nvs.net80211", NVS_READWRITE, &h) != ESP_OK) return false;
        const esp_err_t erased = nvs_erase_all(h);
        if (erased == ESP_OK) nvs_commit(h);
        nvs_close(h);
        if (erased != ESP_OK) return false;
        note("WIFI_NETS_FREED_DRIVER_CACHE");
    }
    return false;
}
// C:WIFI_SCAN: asynchronous scan, answered from loop() when it ends.
uint32_t scanStarted = 0;
bool scanning = false;
void scanCommand() {
    if (otaActive || otaState == OtaState::Trial) return reply("WIFI_SCAN", "WIFI_SCAN_BUSY", false);
    if (scanning) return;  // the running scan answers
    if (!configured) WiFi.mode(WIFI_STA);  // no sender task has started Wi-Fi yet
    WiFi.scanDelete();
    // Default dwell (300 ms a channel): shorter dwells made the scan fail. The radio is away from the
    // hub's channel for a few seconds; the hub expects that silence while it waits for the answer.
    if (WiFi.scanNetworks(true, false) != WIFI_SCAN_RUNNING) return reply("WIFI_SCAN", "WIFI_SCAN_FAILED", false);
    scanning = true;
    scanStarted = millis();
}
void scanStep() {
    if (!scanning) return;
    const int16_t n = WiFi.scanComplete();
    if (n == WIFI_SCAN_RUNNING && millis() - scanStarted < 15000) return;
    scanning = false;
    if (n < 0) {
        WiFi.scanDelete();
        return reply("WIFI_SCAN", "WIFI_SCAN_FAILED", false);
    }
    // strongest entry per SSID, strongest first, at most 16
    constexpr int kMax = 16;
    int pick[kMax], count = 0;
    for (int i = 0; i < n; ++i) {
        if (!WiFi.SSID(i).length()) continue;  // hidden network
        int same = -1;
        for (int k = 0; k < count; ++k)
            if (WiFi.SSID(pick[k]) == WiFi.SSID(i)) same = k;
        if (same >= 0) {
            if (WiFi.RSSI(i) > WiFi.RSSI(pick[same])) pick[same] = i;
            continue;
        }
        if (count < kMax) pick[count++] = i;
        else {
            int weakest = 0;
            for (int k = 1; k < count; ++k)
                if (WiFi.RSSI(pick[k]) < WiFi.RSSI(pick[weakest])) weakest = k;
            if (WiFi.RSSI(i) > WiFi.RSSI(pick[weakest])) pick[weakest] = i;
        }
    }
    std::sort(pick, pick + count, [](int a, int b) { return WiFi.RSSI(a) > WiFi.RSSI(b); });
    static char out[1600];
    int len = snprintf(out, sizeof(out), "WIFI_SCAN\r\nWIFI_SCAN n=%d", count);
    for (int k = 0; k < count; ++k) {
        const String ssid = WiFi.SSID(pick[k]);
        char b64[48];
        size_t m = 0;
        if (mbedtls_base64_encode(reinterpret_cast<uint8_t *>(b64), sizeof(b64), &m,
                                  reinterpret_cast<const uint8_t *>(ssid.c_str()), ssid.length()))
            continue;
        b64[m] = 0;
        len += snprintf(out + len, sizeof(out) - len, " s=%s,r=%d,c=%d,a=%d", b64, int(WiFi.RSSI(pick[k])),
                        int(WiFi.channel(pick[k])), WiFi.encryptionType(pick[k]) == WIFI_AUTH_OPEN ? 0 : 1);
    }
    len += snprintf(out + len, sizeof(out) - len, "\nDone\nmmwDemo:/>\n");
    WiFi.scanDelete();
    if (len > 0 && size_t(len) < sizeof(out)) emit(1, reinterpret_cast<const uint8_t *>(out), size_t(len));
}
// C:HUB_ADDR <a.b.c.d> <port>
void hubCommand(const char *s) {
    if (otaState == OtaState::Trial || otaActive) return reply("HUB_ADDR", "HUB_ADDR_BUSY", false);
    if (netState == NetState::Trial || hubState == NetState::Trial)
        return reply("HUB_ADDR", "HUB_ADDR_TRIAL_PENDING", false);
    unsigned a, b, c, d, port;
    char extra;
    Hub next{};
    if (sscanf(s, "%u.%u.%u.%u %u%c", &a, &b, &c, &d, &port, &extra) != 5 || a > 255 || b > 255 || c > 255 ||
        d > 255 || !port || port > 65535)
        return reply("HUB_ADDR", "HUB_ADDR_BAD", false);
    next.address[0] = uint8_t(a);
    next.address[1] = uint8_t(b);
    next.address[2] = uint8_t(c);
    next.address[3] = uint8_t(d);
    next.port[0] = uint8_t(port & 0xFF);
    next.port[1] = uint8_t(port >> 8);
    if (!validHub(next)) return reply("HUB_ADDR", "HUB_ADDR_BAD", false);
    if (!memcmp(&next, &hub, sizeof(hub))) return reply("HUB_ADDR", "HUB_ADDR_SAME", false);
    Preferences p;
    if (!p.begin(kNamespace, false) || p.putBytes(kHubNextKey, &next, sizeof(next)) != sizeof(next) ||
        !p.putUChar(kHubTrialKey, 1)) {
        p.remove(kHubNextKey);
        p.remove(kHubTrialKey);
        return reply("HUB_ADDR", "HUB_ADDR_STORE_FAILED", false);
    }
    p.end();
    reply("HUB_ADDR", "HUB_ADDR_TRIAL_REBOOT", true);
    delay(800);  // let the sender deliver the reply
    esp_restart();
}
// C:WIFI_NETS <id> <count> {<ssid b64> <password b64 | - | *>}...
void netsCommand(char *s) {
    if (otaState == OtaState::Trial || otaActive) return reply("WIFI_NETS", "WIFI_NETS_BUSY", false);
    if (netState == NetState::Trial || hubState == NetState::Trial)
        return reply("WIFI_NETS", "WIFI_NETS_TRIAL_PENDING", false);
    Nets next{};
    char *save = nullptr;
    const char *id = strtok_r(s, " ", &save);
    const char *count = strtok_r(nullptr, " ", &save);
    if (!id || strlen(id) != 8 || !count || count[1] || count[0] < '1' || count[0] > '0' + int(kMaxNets))
        return reply("WIFI_NETS", "WIFI_NETS_BAD", false);
    for (const char *c = id; *c; ++c)
        if (!isxdigit(uint8_t(*c))) return reply("WIFI_NETS", "WIFI_NETS_BAD", false);
    strcpy(next.id, id);
    next.count = uint8_t(count[0] - '0');
    for (uint8_t i = 0; i < next.count; ++i) {
        const char *ssid = strtok_r(nullptr, " ", &save), *pw = strtok_r(nullptr, " ", &save);
        size_t n = 0;
        Net &net = next.net[i];
        if (!ssid || !pw ||
            mbedtls_base64_decode(reinterpret_cast<uint8_t *>(net.ssid), sizeof(net.ssid) - 1, &n,
                                  reinterpret_cast<const uint8_t *>(ssid), strlen(ssid)) || !n)
            return reply("WIFI_NETS", "WIFI_NETS_BAD", false);
        net.ssid[n] = 0;
        if (!strcmp(pw, "*")) {  // keep the password this module has for that SSID
            bool found = false;
            for (uint8_t k = 0; k < nets.count && !found; ++k)
                if (!strcmp(nets.net[k].ssid, net.ssid)) {
                    memcpy(net.password, nets.net[k].password, sizeof(net.password));
                    found = true;
                }
            if (!found) return reply("WIFI_NETS", "WIFI_NETS_UNKNOWN_PASSWORD", false);
        } else if (strcmp(pw, "-")) {
            n = 0;
            if (mbedtls_base64_decode(reinterpret_cast<uint8_t *>(net.password), sizeof(net.password) - 1, &n,
                                      reinterpret_cast<const uint8_t *>(pw), strlen(pw)))
                return reply("WIFI_NETS", "WIFI_NETS_BAD", false);
            net.password[n] = 0;
        }
    }
    if (strtok_r(nullptr, " ", &save) || !validNets(next)) return reply("WIFI_NETS", "WIFI_NETS_BAD", false);
    if (!storeNext(next)) return reply("WIFI_NETS", "WIFI_NETS_STORE_FAILED", false);
    reply("WIFI_NETS", "WIFI_NETS_TRIAL_REBOOT", true);
    delay(800);  // let the sender deliver the reply
    esp_restart();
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
        snprintf(serialNo, sizeof(serialNo), "JCC-%02X%02X%02X", unsigned((mac >> 24) & 0xff),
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
// Numbered modules are JCC-<year>-<number>; an HRS-... number stored before 2026-12-15 still loads
// and the hub then stores the JCC number with C:SET_SERIAL.
bool validSerial(const char *s) {
    if (strlen(s) != 13 || (strncmp(s, "JCC-", 4) && strncmp(s, "HRS-", 4)) || s[8] != '-') return false;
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
        if (netState == NetState::Trial || hubState == NetState::Trial)
            return reply("OTA_BEGIN", "OTA_WIFI_TRIAL_PENDING", false);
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

// Ask the local network where a hub is; true with its address when one answered.
bool discoverHub(Hub &out) {
    WiFiUDP udp;
    if (!udp.begin(0)) return false;
    char ask[40];
    const int n = snprintf(ask, sizeof(ask), "MRHUB? %s\n", serialNo[0] ? serialNo : "-");
    bool found = false;
    if (udp.beginPacket(WiFi.broadcastIP(), kDiscoverPort) && udp.write(reinterpret_cast<uint8_t *>(ask), n) &&
        udp.endPacket()) {
        const uint32_t start = millis();
        while (!found && millis() - start < kDiscoverWaitMs) {
            if (udp.parsePacket() > 0) {
                char text[32] = "";
                const int got = udp.read(reinterpret_cast<uint8_t *>(text), sizeof(text) - 1);
                unsigned port = 0;
                if (got > 0 && (text[got] = 0, sscanf(text, "MRHUB %u", &port) == 1) && port && port <= 65535) {
                    const IPAddress ip = udp.remoteIP();
                    for (int i = 0; i < 4; ++i) out.address[i] = ip[i];
                    out.port[0] = uint8_t(port & 0xFF);
                    out.port[1] = uint8_t(port >> 8);
                    found = validHub(out);
                }
            } else {
                vTaskDelay(pdMS_TO_TICKS(50));
            }
        }
    }
    udp.stop();
    return found;
}
// Keep a hub found by discovery as this module's hub address (it has just completed the handshake).
void adoptHub(const Hub &found) {
    hub = found;
    Preferences p;
    if (p.begin(kNamespace, false) && p.putBytes(kHubKey, &found, sizeof(found)) == sizeof(found))
        p.putString(kHubLastKey, "ok");
    hubState = NetState::Confirmed;
    char text[24], msg[48];
    hubText(found, text, sizeof(text));
    snprintf(msg, sizeof(msg), "HUB_FOUND hub=%s", text);
    note(msg);
}

void sender(void *) {
    WiFi.persistent(false);
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.setSleep(false);
    auto join = [](int i) {
        const Net &n = nets.net[i];
        WiFi.setMinSecurity(n.password[0] ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN);
        WiFi.begin(n.ssid, n.password[0] ? n.password : nullptr);
    };
    join(netIndex.load());
    uint32_t wifiSince = millis(), hubSince = millis();  // last time Wi-Fi / a hub session was up
    auto next = [&]() {  // the next network, or the same one again when there is only one
        netIndex.store((netIndex.load() + 1) % nets.count);
        WiFi.disconnect();
        join(netIndex.load());
        wifiSince = hubSince = millis();
    };
    IPAddress address(hub.address[0], hub.address[1], hub.address[2], hub.address[3]);
    uint16_t port = hubPort(hub);
    // No discovery while an address or network list is on trial: that change must prove itself.
    const bool mayDiscover = hubState != NetState::Trial && netState != NetState::Trial;
    uint32_t discoveredAt = 0;
    WiFiClientSecure client;
    client.setPreSharedKey(kIdentity, config.key);
    client.setHandshakeTimeout(5);
    for (;;) {
        if (WiFi.status() != WL_CONNECTED) {
            if (millis() - wifiSince > kNetNoWifiMs) next();
            vTaskDelay(pdMS_TO_TICKS(500));
            continue;
        }
        wifiSince = millis();
        bool up = client.connect(address, port, 4000);
        if (!up) {
            char error[64];
            tlsError.store(client.lastError(error, sizeof(error)));
            Hub found{};
            if (mayDiscover && millis() - hubSince > kDiscoverAfterMs &&
                (!discoveredAt || millis() - discoveredAt > kDiscoverEveryMs)) {
                discoveredAt = millis();
                if (discoverHub(found) && memcmp(&found, &hub, sizeof(hub))) {
                    const IPAddress there(found.address[0], found.address[1], found.address[2], found.address[3]);
                    up = client.connect(there, hubPort(found), 4000);
                    if (up) {
                        address = there;
                        port = hubPort(found);
                        adoptHub(found);
                    }
                }
            }
        }
        if (!up) {
            if (millis() - hubSince > kNetNoHubMs) next();  // Wi-Fi without a route to the hub
            vTaskDelay(pdMS_TO_TICKS(2000));
            continue;
        }
        hubSince = millis();
        tlsError.store(0);
        // A Wi-Fi stall of a few seconds must not end the session: frames that do not fit wait in
        // the slots or are dropped (the hub sees a sequence gap), and the hub ends a silent session
        // itself after 10 s (2026-12-14, HRS-2026-0003: ~30 reconnects in 10 minutes with 3 s).
        client.setTimeout(10);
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
        hubSince = wifiSince = millis();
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
    } else if (!usb && !strncmp(s, "C:HUB_ADDR ", 11)) {
        hubCommand(s + 11);
    } else if (!strcmp(s, "C:WIFI_SCAN")) {  // also over USB: which networks can this module see?
        scanCommand();
    } else if (!usb && !strncmp(s, "C:WIFI_NETS ", 12)) {
        char buf[kNetLine];
        strlcpy(buf, s + 12, sizeof(buf));
        netsCommand(buf);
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
#ifdef HRS_DIAG
    } else if (!strcmp(s, "C:DIAG_DATA")) {
        // Find where the radar's data stream reaches this board: count bytes and TI magic words on each
        // candidate input pin (data UART at 921600), and on the CLI port while no command is waiting.
        static const int pins[] = {18, 4, 13, 14, 15, 19, 22, 23, 25, 26, 27, 33, 34, 35, 36, 39, 12, 2, 0};
        char out[700];
        int len = snprintf(out, sizeof(out), "DIAG_DATA");
        uint8_t buf[256];
        for (int pin : pins) {
            uart_set_pin(dataPort, UART_PIN_NO_CHANGE, pin, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE);
            delay(20);
            uart_flush_input(dataPort);
            uint32_t bytes = 0, magic = 0, matched = 0;
            const uint32_t start = millis();
            while (millis() - start < 500) {
                const int n = uart_read_bytes(dataPort, buf, sizeof(buf), pdMS_TO_TICKS(20));
                for (int i = 0; i < n; ++i) {
                    matched = buf[i] == kMagic[matched] ? matched + 1 : (buf[i] == kMagic[0] ? 1 : 0);
                    if (matched == 8) { ++magic; matched = 0; }
                }
                if (n > 0) bytes += n;
            }
            if (len < int(sizeof(out)) - 40) len += snprintf(out + len, sizeof(out) - len, " p%d=%lu/%lu", pin,
                                                          (unsigned long)bytes, (unsigned long)magic);
        }
        uart_set_pin(dataPort, UART_PIN_NO_CHANGE, 18, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE);
        uart_flush_input(dataPort);
        uint32_t cli = 0;
        const uint32_t start = millis();
        while (millis() - start < 500) {
            const int n = uart_read_bytes(cliPort, buf, sizeof(buf), pdMS_TO_TICKS(20));
            if (n > 0) cli += n;
        }
        snprintf(out + len, sizeof(out) - len, " cli=%lu running=%d", (unsigned long)cli, int(running));
        reply("DIAG_DATA", out, true);
    } else if (!strncmp(s, "C:DIAG_DUMP ", 12)) {
        // C:DIAG_DUMP <baud>: the data pin at that speed for 400 ms: bytes, TI magic words, first bytes in hex.
        const int baud = atoi(s + 12);
        uart_set_baudrate(dataPort, baud);
        delay(20);
        uart_flush_input(dataPort);
        uint8_t buf[256], head[96];
        size_t kept = 0;
        uint32_t bytes = 0, magic = 0, matched = 0;
        const uint32_t start = millis();
        while (millis() - start < 400) {
            const int n = uart_read_bytes(dataPort, buf, sizeof(buf), pdMS_TO_TICKS(20));
            for (int i = 0; i < n; ++i) {
                if (kept < sizeof(head)) head[kept++] = buf[i];
                matched = buf[i] == kMagic[matched] ? matched + 1 : (buf[i] == kMagic[0] ? 1 : 0);
                if (matched == 8) { ++magic; matched = 0; }
            }
            if (n > 0) bytes += n;
        }
        uart_set_baudrate(dataPort, 921600);
        uart_flush_input(dataPort);
        char out[320];
        int len = snprintf(out, sizeof(out), "DIAG_DUMP baud=%d bytes=%lu magic=%lu hex=", baud,
                           (unsigned long)bytes, (unsigned long)magic);
        for (size_t i = 0; i < kept && len < int(sizeof(out)) - 3; ++i) len += snprintf(out + len, sizeof(out) - len, "%02x", head[i]);
        reply("DIAG_DUMP", out, true);
#endif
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
        char ssid[48] = "-";
        size_t n = 0;
        const Net &use = nets.net[netIndex.load()];
        if (nets.count && !mbedtls_base64_encode(reinterpret_cast<uint8_t *>(ssid), sizeof(ssid), &n,
                                                 reinterpret_cast<const uint8_t *>(use.ssid), strlen(use.ssid)))
            ssid[n] = 0;
        nvs_stats_t nv{};
        nvs_get_stats(nullptr, &nv);
        char nvsNs[160] = "";  // entries per namespace (diagnosis of a full NVS)
        struct NsCount { char name[16]; unsigned n; } counts[10]{};
        size_t nNs = 0;
        for (nvs_iterator_t it = nvs_entry_find("nvs", nullptr, NVS_TYPE_ANY); it; it = nvs_entry_next(it)) {
            nvs_entry_info_t info;
            nvs_entry_info(it, &info);
            size_t k = 0;
            while (k < nNs && strcmp(counts[k].name, info.namespace_name)) ++k;
            if (k == nNs && nNs < 10) strlcpy(counts[nNs++].name, info.namespace_name, sizeof(counts[0].name));
            if (k < nNs) ++counts[k].n;
        }
        for (size_t k = 0; k < nNs; ++k) {
            const size_t len = strlen(nvsNs);
            snprintf(nvsNs + len, sizeof(nvsNs) - len, "%s%s:%u", k ? "," : "", counts[k].name, counts[k].n);
        }
        char hubNow[24];
        hubText(hub, hubNow, sizeof(hubNow));
        char info[760];
        snprintf(info, sizeof(info),
                 "HRS_WIFI1 state=%s radar=%s frames=%lu gaps=%lu uart_overflow=%lu sent=%lu dropped=%lu "
                 "write_errors=%lu configured=%d wifi=%d tls=%d ip=%u.%u.%u.%u rssi=%d tls_error=%d "
                 "dram_free=%u dram_min=%u nets_id=%s nets_state=%s nets_failed=%s net=%d/%u ssid_b64=%s "
                 "nvs_used=%u nvs_free=%u nvs_total=%u nvs_ns=%s hub=%s hub_state=%s hub_failed=%s data_baud=%d",
                 configured ? "BRIDGE" : "WIFI_UNCONFIGURED", running ? "RUN" : "WAIT",
                 (unsigned long)radarFrames.load(), (unsigned long)radarGaps.load(),
                 (unsigned long)uartOverflow.load(), (unsigned long)sentFrames.load(),
                 (unsigned long)droppedFrames.load(), (unsigned long)writeErrors.load(), int(configured),
                 int(online), int(session.load() & 1u), unsigned(ip[0]), unsigned(ip[1]), unsigned(ip[2]),
                 unsigned(ip[3]), online ? int(WiFi.RSSI()) : 0, tlsError.load(),
                 unsigned(heap_caps_get_free_size(MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL)),
                 unsigned(heap_caps_get_minimum_free_size(MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL)),
                 nets.id[0] ? nets.id : "-", netNames[int(netState)], netFailed[0] ? netFailed : "-",
                 netIndex.load() + 1, unsigned(nets.count), ssid, unsigned(nv.used_entries),
                 unsigned(nv.free_entries), unsigned(nv.total_entries), nvsNs[0] ? nvsNs : "-", hubNow,
                 netNames[int(hubState)], hubFailed[0] ? hubFailed : "-", kDataBauds[dataBaud]);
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
    if (configured) {
        loadNets();
        loadHub();
    }
    const bool uart = startUart(cliPort, 115200, 10, 9, 1024) &&
                      startUart(dataPort, 921600, -1, 18, 16 * 1024);
    if (configured) xTaskCreatePinnedToCore(sender, "hrs-wifi-tx", 8192, nullptr, 2, nullptr, 0);
    char banner[96];
    snprintf(banner, sizeof(banner), "HRS_WIFI_BRIDGE %s serial=%s ota=%s", !uart ? "UART_INIT_FAILED" :
             configured ? "READY" : "WIFI_UNCONFIGURED", serialNo, otaNames[int(otaState)]);
    note(banner);
    if (uart) resetRadar();
}

// Until the first frame arrives after the radar starts, switch the data UART speed every kBaudTryMs.
void dataBaudStep() {
    if (!running || otaActive || radarFrames.load()) return;
    if (!baudSince) baudSince = millis();
    if (millis() - baudSince < kBaudTryMs) return;
    dataBaud = (dataBaud + 1) % 2;
    uart_set_baudrate(dataPort, kDataBauds[dataBaud]);
    uart_flush_input(dataPort);
    packetSize = 0;
    baudSince = millis();
}
void dataBaudNote() {
    static bool told = false;
    if (told || !radarFrames.load()) return;
    told = true;
    char msg[40];
    snprintf(msg, sizeof(msg), "RADAR_BAUD %d", kDataBauds[dataBaud]);
    note(msg);
}

void loop() {
    pumpCli();
    autoConfig();
    pumpData();
    dataBaudStep();
    dataBaudNote();
    while (Serial.available()) feed(char(Serial.read()), true, command, commandSize, sizeof(command));
    char c;
    while (xStreamBufferReceive(inbound, &c, 1, 0) == 1) feed(c, false, netCommand, netCommandSize, sizeof(netCommand));
    if (otaActive && session.load() != otaSession) otaStop();  // the hub went away mid-update
    otaTrialStep();
    netTrialStep();
    hubTrialStep();
    scanStep();
    delay(1);
}
