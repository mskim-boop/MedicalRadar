#include <Arduino.h>
#include <driver/uart.h>
#include <esp_heap_caps.h>
#include <esp_bt.h>
#include <esp_partition.h>
#include <esp_timer.h>
#include <esp_ota_ops.h>
#include <time.h>
#include <freertos/semphr.h>
#include <atomic>
#include <memory>
#include <new>
#ifndef HRS_HIL
#include <nvs.h>
#include <mbedtls/sha256.h>
#endif
#include "../gui_parity/processor.hpp"
#include "../gui_parity/hil_trace.hpp"
#include "sensor_profile.h"

#ifdef HRS_HIL
namespace hrs { HilTrace hil_trace{}; }
extern "C" const uint8_t hil_forward_start[], hil_forward_end[];
#endif

size_t getArduinoLoopTaskStackSize() {
#ifdef HRS_HIL
    return 10240;
#else
    return 8192;
#endif
}

namespace {
using namespace hrs;
constexpr uart_port_t cliPort = UART_NUM_1, dataPort = UART_NUM_2;
#ifdef HRS_HIL
constexpr uart_port_t ingressPort = UART_NUM_0;
#else
constexpr uart_port_t ingressPort = dataPort;
#endif
constexpr unsigned driverRxBytes = 6144, ingressBytes = 8192, ingressBankBytes = 1024;
static_assert(ingressBytes % ingressBankBytes == 0, "complete ingress banks");
constexpr uint8_t magic[8] = {2, 1, 4, 3, 6, 5, 8, 7};
// Classic ESP32 IRAM data must use aligned, volatile 32-bit accesses.
IRAM_ATTR static volatile uint32_t historyIram[HistoryStorage::iram_words]{};
static uint32_t historyDram[HistoryStorage::dram_words]{};
HistoryStorage history{historyIram, historyDram};
std::unique_ptr<HistoryStorage::Block[]> banks[HistoryStorage::banks];
SpectrumFft sharedFft;
SpectrumWorkspace workspace(sharedFft);
StaticSemaphore_t fftMutexControl;
SemaphoreHandle_t fftMutex = nullptr;
static uint8_t pending[Processor::max_packet];
static char command[128], cliReply[384];
size_t pendingSize = 0, commandSize = 0, cliReplySize = 0;
uint32_t seq = 0, badFrames = 0, frames = 0, overflows = 0, worstUs = 0;
uint32_t frameGaps = 0, lastRadarFrame = 0;
uint32_t worstFrontUs = 0, queueDrops = 0, queuePeak = 0, queued = 0;
uint32_t workerStack = 0, helperStack = 0, historyOverruns = 0, historyPeak = 0, streamEpoch = 1;
bool resetWorkerMetrics = false, pipelineReady = false;
uint32_t boot = 0, sentAt = 0;
int configIndex = 0;
bool waiting = false, running = false, uartReady = false;
bool haveRadarFrame = false;
esp_err_t btRelease = ESP_FAIL;
QueueHandle_t cliEvents, ingressEvents;
std::unique_ptr<uint8_t[]> ingress[ingressBytes/ingressBankBytes];
std::atomic<uint32_t> rxHead{0}, rxTail{0}, rxFifo{0}, rxFull{0}, rxBad{0}, rxPeak{0}, rxStack{0};
#ifndef HRS_HIL
std::atomic<bool> rxFlushRequested{false};
#endif
uint32_t seenRxOverflow = 0, seenRxBad = 0;
StaticTask_t rxControl;
StackType_t rxWords[3072/sizeof(StackType_t)];
TaskHandle_t rxTask = nullptr;
Profile profile;
std::unique_ptr<Processor> monitor;
spi_flash_mmap_handle_t profileMapping;
const char *profileState = "NEEDS_PROFILE";
unsigned resourceStage = 0, resourceFree = 0, resourceLargest = 0;
#ifdef HRS_HIL
const uint8_t *centeredBase = nullptr;
size_t centeredSize = 0, hilExpected = 0;
bool hilActive = false, hilHaveFrame = false;
uint32_t hilLast = 0, hilGaps = 0, hilBegin = 0, hilStreamRemaining = 0, hilSegment = 0;
uint32_t hilFreeRemaining = 0;
uint32_t hilExpectedCrc = 0;
uint8_t hilHeader[8];
size_t hilHeaderSize = 0;
#else
constexpr const char *fallNamespace = "hrs_alarm", *fallKey = "fall_code";
uint32_t installedCrc = 0;
char installedSha[65]{};
unsigned rawRemaining = 0, rawCount = 0, rawGaps = 0;
uint32_t rawLast = 0, rawDeadline = 0;
uint8_t savedFall = fall_normal;
uint32_t fallStoreAttempt = 0;
bool fallStoreError = false;
// Module identity and the 1 Hz SUM1 summary line (output only; no algorithm state).
constexpr const char *idNamespace = "hrs_id", *idKey = "serial";
char serialNo[16] = "";
bool serialProvisional = true, clockSynced = false, sumHaveScene = false, sumFall = false;
int64_t clockOffsetMs = 0;
int sumPresence = -1, sumHeart = -1, sumBreath = -1;
uint32_t sumHeartAt = 0, sumBreathAt = 0, sumLastAt = 0;
constexpr uint32_t vitalsHoldMs = 10000;
#endif

// Compact 20-frame ring. Hardware UART is drained on the Arduino core even
// while the 2-second spectral evaluation owns the other core. Slot indexes
// have one owner at a time, passed by FreeRTOS queues.
struct DspSlot {
    VitalInput input;
    Measurement measurement;
    uint32_t accepted, front, work, epoch, stack, helper_stack, peak, overruns;
    bool clear_metrics;
#ifdef HRS_HIL
    HilTrace stage;
    uint32_t payload_crc;
#endif
};
constexpr unsigned slotCount = 20;
DspSlot dspSlots[slotCount];
QueueHandle_t freeSlots, workSlots, doneSlots;
StaticQueue_t queueControls[3];
uint8_t queueBytes[3][slotCount];
StaticTask_t workerControl;
StackType_t workerWords[11264/sizeof(StackType_t)];
DspSlot &getSlot(unsigned i) { return dspSlots[i]; }

// A preemptible spectral helper runs on the input core. UART and spatial
// processing have higher priority. Only independent candidates are sent here.
class RadarSpectrumAssistant final : public SpectrumAssistant {
    std::unique_ptr<SpectrumWorkspace> workspace;
    SpectralResult *out = nullptr;
    bool heart = false;
    double breath = 0;
    StaticSemaphore_t semaphoreControl;
    SemaphoreHandle_t available = nullptr;
    StaticTask_t taskControl;
    static constexpr size_t stackBytes = 6144;
    std::unique_ptr<StackType_t[]> stack;
    TaskHandle_t task = nullptr;
    uint32_t minimum = 0;

    void run() {
        for (;;) {
            ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
            const Samples &phase = workspace->selected;
            out->found = heart ? cardiac_peak(*workspace, phase, breath, out->hz, out->strength)
                               : breathing_peak(*workspace, phase, out->hz, out->strength);
            minimum = uxTaskGetStackHighWaterMark(nullptr);
            xSemaphoreGive(available);
        }
    }
  public:
    bool reserve() {
        workspace.reset(new(std::nothrow) SpectrumWorkspace(sharedFft));
        stack.reset(new(std::nothrow) StackType_t[stackBytes/sizeof(StackType_t)]);
        return workspace && stack && workspace->reserve();
    }
    bool setup() {
        available = xSemaphoreCreateBinaryStatic(&semaphoreControl);
        if (!available) return false;
        xSemaphoreGive(available);
        task = xTaskCreateStaticPinnedToCore([](void *self) {
            static_cast<RadarSpectrumAssistant *>(self)->run();
        }, "hrs-spectrum", stackBytes, this, 1, stack.get(), &taskControl, xPortGetCoreID());
        return task != nullptr;
    }
    Samples *acquire() override { return xSemaphoreTake(available, 0) ? &workspace->selected : nullptr; }
    void start(bool isHeart, double rr, SpectralResult &result) override {
        heart = isHeart;
        breath = rr;
        out = &result;
        xTaskNotifyGive(task);
    }
    void finish() override {
        xSemaphoreTake(available, portMAX_DELAY);
        xSemaphoreGive(available);
    }
    uint32_t watermark() const { return minimum; }
} spectrumAssistant;

void dspWorker(void *) {
    uint32_t epoch = 0;
    for (;;) {
        uint8_t i;
        xQueueReceive(workSlots, &i, portMAX_DELAY);
        auto &slot = getSlot(i);
        if (slot.epoch != epoch) {
            monitor->reset_vitals(slot.clear_metrics);
            epoch = slot.epoch;
        }
#ifdef HRS_HIL
        hil_trace.append = hil_trace.rank = hil_trace.breath = hil_trace.heart = 0;
        hil_trace.iterations[0] = hil_trace.iterations[1] = 0;
#endif
        const uint32_t begin = micros();
        monitor->measure_vitals(slot.measurement, slot.input);
        slot.work = micros()-begin;
        slot.peak = monitor->peak_history_bytes();
        slot.overruns = monitor->history_overflow_count();
        slot.stack = uxTaskGetStackHighWaterMark(nullptr);
        slot.helper_stack = spectrumAssistant.watermark();
#ifdef HRS_HIL
        slot.stage.append = hil_trace.append;
        slot.stage.rank = hil_trace.rank;
        slot.stage.breath = hil_trace.breath;
        slot.stage.heart = hil_trace.heart;
        slot.stage.iterations[0] = hil_trace.iterations[0];
        slot.stage.iterations[1] = hil_trace.iterations[1];
#endif
        xQueueSend(doneSlots, &i, portMAX_DELAY);
        vTaskDelay(1);
    }
}

bool startPipeline() {
    freeSlots = xQueueCreateStatic(slotCount, sizeof(uint8_t), queueBytes[0], &queueControls[0]);
    workSlots = xQueueCreateStatic(slotCount, sizeof(uint8_t), queueBytes[1], &queueControls[1]);
    doneSlots = xQueueCreateStatic(slotCount, sizeof(uint8_t), queueBytes[2], &queueControls[2]);
    if (!freeSlots || !workSlots || !doneSlots) {
        profileState = "PIPELINE_QUEUE_ERROR";
        return false;
    }
    fftMutex = xSemaphoreCreateMutexStatic(&fftMutexControl);
    if (!fftMutex) {
        profileState = "PIPELINE_FFT_MUTEX_ERROR";
        return false;
    }
    sharedFft.lock = [] { xSemaphoreTake(fftMutex, portMAX_DELAY); };
    sharedFft.unlock = [] { xSemaphoreGive(fftMutex); };
    vTaskPrioritySet(nullptr, 3);
    if (!spectrumAssistant.setup()) {
        profileState = "PIPELINE_SPECTRUM_TASK_ERROR";
        return false;
    }
    monitor->set_spectrum_assistant(&spectrumAssistant);
    if (!xTaskCreateStaticPinnedToCore(dspWorker, "hrs-vitals", sizeof(workerWords), nullptr, 1,
                                     workerWords, &workerControl, 0)) {
        profileState = "PIPELINE_TASK_ERROR";
        return false;
    }
    for (uint8_t i = 0; i < slotCount; ++i)
        xQueueSend(freeSlots, &i, 0);
    return true;
}

uint32_t u32(const uint8_t *p) {
    return uint32_t(p[0]) | uint32_t(p[1]) << 8 | uint32_t(p[2]) << 16 | uint32_t(p[3]) << 24;
}
void emit(uint8_t channel, const uint8_t *data, uint16_t size) {
    uint32_t s = seq++;
    const uint8_t header[] = {'R','8','B','R', channel, uint8_t(size), uint8_t(size>>8),
                              uint8_t(s), uint8_t(s>>8), uint8_t(s>>16), uint8_t(s>>24)};
#ifdef HRS_HIL
    uart_write_bytes(ingressPort, header, sizeof(header));
    uart_write_bytes(ingressPort, data, size);
#else
    Serial.write(header, sizeof(header));
    Serial.write(data, size);
#endif
}
void note(const char *msg) {
    emit(0, reinterpret_cast<const uint8_t *>(msg), strlen(msg));
}
void reply(const char *cmd, const char *line, bool ok) {
    char out[520];
    int n = snprintf(out, sizeof(out), "%s\r\n%s\n%s\nmmwDemo:/>\n",
                     cmd, line, ok ? "Done" : "Error -1");
    if (n > 0 && size_t(n) < sizeof(out))
        emit(1, reinterpret_cast<const uint8_t *>(out), uint16_t(n));
}
#ifndef HRS_HIL
void emitRaw(const uint8_t *packet, size_t size) {
    if (!rawRemaining) return;
    if (int32_t(millis() - rawDeadline) >= 0) {
        rawRemaining = 0;
        note("RAW_CAPTURE_TIMEOUT");
        return;
    }
    const uint32_t frame = u32(packet + 20);
    if (rawCount && frame - rawLast != 1) ++rawGaps;
    rawLast = frame;
    ++rawCount;
    --rawRemaining;
    const unsigned wireSize = size + 4;
    const uint32_t s = seq++, crc = crc32_ieee(packet, size);
    const uint8_t head[] = {'R','8','B','R',3,uint8_t(wireSize),uint8_t(wireSize>>8),
                            uint8_t(s),uint8_t(s>>8),uint8_t(s>>16),uint8_t(s>>24)};
    const uint8_t tail[] = {uint8_t(crc),uint8_t(crc>>8),uint8_t(crc>>16),uint8_t(crc>>24)};
    Serial.write(head, sizeof(head));
    Serial.write(packet, size);
    Serial.write(tail, sizeof(tail));
}
#endif
void loadProfile() {
    // Use the unused SPIFFS slot without changing partition addresses.
    // Its contents are an HRP2 blob, not a mounted filesystem.
    auto part = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_DATA_SPIFFS, "spiffs");
    if (!part) return;
    const void *mapped = nullptr;
    if (esp_partition_mmap(part, 0, part->size, SPI_FLASH_MMAP_DATA, &mapped, &profileMapping) != ESP_OK) {
        profileState = "PROFILE_MAP_ERROR";
        return;
    }
    const auto *base = static_cast<const uint8_t *>(mapped);
#ifdef HRS_HIL
    centeredBase = base;
    centeredSize = part->size;
#endif
    if (load_partition_profile(base, part->size, profile)) {
#ifndef HRS_HIL
        installedCrc = u32(base+8);
        const size_t length = (44 + size_t(u32(base+4)) + 3) & ~size_t(3);
        unsigned char digest[32];
        if (length <= part->size && mbedtls_sha256_ret(base, length, digest, 0) == 0) {
            constexpr char hex[] = "0123456789abcdef";
            for (unsigned i = 0; i < sizeof(digest); ++i) {
                installedSha[2*i] = hex[digest[i]>>4];
                installedSha[2*i+1] = hex[digest[i]&15];
            }
        }
#endif
        monitor.reset(new(std::nothrow) Processor(profile, workspace, history));
        profileState = "PROCESSOR_RESOURCE_ERROR";
        if (monitor && !monitor->initialized()) {
            profileState = "PROCESSOR_PART_RESOURCE_ERROR";
            monitor.reset();
        }
        if (monitor) profileState = "READY";
    } else if (part->size >= 4 && memcmp(base, "HRP2", 4) == 0) {
        profileState = "PROFILE_INVALID";
    }
    if (!monitor) {
#ifdef HRS_HIL
        centeredBase = nullptr;
#endif
        spi_flash_munmap(profileMapping);
    }
}

bool reserveHistory() {
    for (unsigned i = 0; i < history.banks; ++i) {
        banks[i].reset(new(std::nothrow) HistoryStorage::Block[history.bank_blocks]);
        history.bank[i] = banks[i].get();
        if (!banks[i]) {
            profileState = "HISTORY_BANK_RESOURCE_ERROR";
            constexpr auto dram = MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL;
            resourceStage = i+1;
            resourceFree = heap_caps_get_free_size(dram);
            resourceLargest = heap_caps_get_largest_free_block(dram);
            for (auto &bank : banks) bank.reset();
            return false;
        }
    }
    return true;
}

void resetInput(bool resetSequence = true) {
    if (resetSequence) haveRadarFrame = false;
    ++streamEpoch;
    if (monitor) monitor->reset_spatial();
}
void disconnectStream(bool resetSequence = true) {
    pendingSize = 0;
    resetInput(resetSequence);
}
void resetRadar() {
    running = false;
    disconnectStream();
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
#ifndef HRS_HIL
    if (rxTask) {
        // uart_read_bytes holds the IDF RX mutex even while blocked. A lower
        // priority task must not contend for it with the dedicated reader.
        rxFlushRequested.store(true, std::memory_order_release);
        xTaskNotifyGive(rxTask);
        const uint32_t started = millis();
        while (rxFlushRequested.load(std::memory_order_acquire) && millis()-started < 100)
            delay(1);
        if (rxFlushRequested.load(std::memory_order_acquire)) note("DATA_FLUSH_TIMEOUT");
    } else {
        uart_flush_input(dataPort);
    }
#endif
    rxTail.store(rxHead.load(std::memory_order_acquire), std::memory_order_release);
    boot = millis();
    configIndex = 0;
    cliReplySize = 0;
    waiting = false;
}
bool startUart(uart_port_t port, int baud, int tx, int rx, int bytes, QueueHandle_t *events,
               int txBytes = 0, unsigned eventsCount = 8) {
    uart_config_t cfg{};
    cfg.baud_rate = baud;
    cfg.data_bits = UART_DATA_8_BITS;
    cfg.parity = UART_PARITY_DISABLE;
    cfg.stop_bits = UART_STOP_BITS_1;
    cfg.flow_ctrl = UART_HW_FLOWCTRL_DISABLE;
    cfg.source_clk = UART_SCLK_APB;
    return uart_param_config(port, &cfg) == ESP_OK &&
           uart_set_pin(port, tx, rx, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE) == ESP_OK &&
           uart_driver_install(port, bytes, txBytes, eventsCount, events, 0) == ESP_OK;
}

// Single producer/consumer byte ring. The producer never runs DSP, formats
// output, takes the FFT lock, or waits for USB TX. Only overflow recovery
// resets the frame parser, on the consumer side.
void receiveRadar(void *) {
    for (;;) {
#ifndef HRS_HIL
        if (rxFlushRequested.load(std::memory_order_acquire)) {
            uart_flush_input(ingressPort);
            rxFlushRequested.store(false, std::memory_order_release);
        }
#endif
        uart_event_t event;
        while (xQueueReceive(ingressEvents, &event, 0) == pdTRUE) {
            if (event.type == UART_FIFO_OVF) rxFifo.store(rxFifo.load() + 1);
            else if (event.type == UART_BUFFER_FULL) rxFull.store(rxFull.load() + 1);
            else if (event.type == UART_FRAME_ERR || event.type == UART_PARITY_ERR)
                rxBad.store(rxBad.load() + 1);
        }
        const uint32_t head = rxHead.load(std::memory_order_relaxed);
        const uint32_t used = head - rxTail.load(std::memory_order_acquire);
        const unsigned pos = head % ingressBytes;
        const unsigned inBank = pos % ingressBankBytes;
        const unsigned n = std::min({ingressBytes - used, ingressBankBytes - inBank, 256u});
        if (!n) {
            ulTaskNotifyTake(pdTRUE, 1);
            continue;
        }
        const int got = uart_read_bytes(ingressPort, ingress[pos/ingressBankBytes].get()+inBank, n, 1);
        if (got > 0) {
            rxHead.store(head + unsigned(got), std::memory_order_release);
            const uint32_t depth = head + unsigned(got) - rxTail.load(std::memory_order_acquire);
            if (depth > rxPeak.load()) rxPeak.store(depth);
            // Walk the stack only at frame-scale intervals, never for every FIFO burst.
            if ((head ^ (head + unsigned(got))) & 4096)
                rxStack.store(uxTaskGetStackHighWaterMark(nullptr));
        }
    }
}
unsigned ingressAvailable() {
    return rxHead.load(std::memory_order_acquire) - rxTail.load(std::memory_order_relaxed);
}
unsigned takeIngress(uint8_t *out, unsigned limit) {
    const uint32_t tail = rxTail.load(std::memory_order_relaxed);
    const unsigned n = std::min(limit, ingressAvailable());
    if (!n) return 0;
    for (unsigned off = 0; off < n;) {
        const unsigned pos = (tail+off) % ingressBytes, inBank = pos % ingressBankBytes;
        const unsigned part = std::min(n-off, ingressBankBytes-inBank);
        memcpy(out+off, ingress[pos/ingressBankBytes].get()+inBank, part);
        off += part;
    }
    rxTail.store(tail+n, std::memory_order_release);
    if (rxTask) xTaskNotifyGive(rxTask);
    return n;
}
bool startIngress() {
    // ESP32's default threshold of 120 leaves 8 bytes (~87 us) before FIFO
    // overflow. 32 leaves 96 bytes (~1.04 ms) at 921600 baud 8N1.
    if (uart_set_rx_full_threshold(ingressPort, 32) != ESP_OK ||
        uart_set_rx_timeout(ingressPort, 2) != ESP_OK) return false;
    rxTask = xTaskCreateStaticPinnedToCore(receiveRadar, "hrs-uart-rx", sizeof(rxWords), nullptr,
                                          configMAX_PRIORITIES-2, rxWords, &rxControl, xPortGetCoreID());
    return rxTask != nullptr;
}
bool reserveIngress() {
    for (unsigned i = 0; i < ingressBytes/ingressBankBytes; ++i) {
        ingress[i].reset(new(std::nothrow) uint8_t[ingressBankBytes]);
        if (!ingress[i]) {
            profileState = "INGRESS_BANK_RESOURCE_ERROR";
            constexpr auto dram = MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL;
            resourceStage = i+1;
            resourceFree = heap_caps_get_free_size(dram);
            resourceLargest = heap_caps_get_largest_free_block(dram);
            for (auto &entry : ingress) entry.reset();
            return false;
        }
    }
    return true;
}
void serviceRxFaults() {
    const uint32_t faults = rxFifo.load() + rxFull.load(), bad = rxBad.load();
    if (faults != seenRxOverflow) {
        overflows += faults - seenRxOverflow;
        seenRxOverflow = faults;
        // Do not flush intact bytes on a full driver ring. The sync scanner
        // recovers framing, and the previous TI ID remains for gap detection.
        disconnectStream(false);
        note("DATA_OVERFLOW");
    }
    if (bad != seenRxBad) {
        badFrames += bad - seenRxBad;
        seenRxBad = bad;
        disconnectStream(false);
    }
}
void readCliEvents() {
    uart_event_t event;
    while (xQueueReceive(cliEvents, &event, 0) == pdTRUE) {
        if (event.type == UART_FIFO_OVF || event.type == UART_BUFFER_FULL) {
            ++overflows;
            uart_flush_input(cliPort);
            xQueueReset(cliEvents);
            note("CLI_OVERFLOW");
        }
    }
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
    readCliEvents();
    uint8_t chunk[128];
    int n;
    while ((n = uart_read_bytes(cliPort, chunk, sizeof(chunk), 0)) > 0) {
        emit(1, chunk, n);
        if (!waiting) continue;
        for (int i = 0; i < n; ++i) {
            if (cliReplySize == sizeof(cliReply)) {
                memmove(cliReply, cliReply + cliReplySize - 8, 8);
                cliReplySize = 8;
            }
            cliReply[cliReplySize++] = char(chunk[i]);
            if (cliReplySize >= 4 && !memcmp(cliReply+cliReplySize-4, "Done", 4)) {
                waiting = false;
                if (++configIndex >= SENSOR_PROFILE_COUNT) running = true;
                break;
            }
        }
    }
}
void emitMeasurement(char (&line)[100], int n) {
    if (n <= 0 || size_t(n)+11 > sizeof(line)) return;
    auto crc = crc32_ieee(reinterpret_cast<const uint8_t *>(line), size_t(n));
    n += snprintf(line+n, sizeof(line)-n, "*%08lx\n", (unsigned long)crc);
    emit(2, reinterpret_cast<const uint8_t *>(line), n);
}
#ifndef HRS_HIL
void loadFall() {
    nvs_handle_t handle;
    auto status = nvs_open(fallNamespace, NVS_READONLY, &handle);
    if (status == ESP_OK) {
        status = nvs_get_u8(handle, fallKey, &savedFall);
        nvs_close(handle);
    }
    if (status == ESP_ERR_NVS_NOT_FOUND) savedFall = fall_normal;  // First installation.
    else if (status != ESP_OK || savedFall > fall_cleared_manual) {
        savedFall = UINT8_MAX;
        fallStoreError = true;
        note("FALL_STORE_READ_ERROR assumed latched");
    }
    monitor->restore_fall(savedFall == UINT8_MAX ? uint8_t(fall_latched) : savedFall);
}
void saveFall(Measurement &m) {
    if (m.fall_code == savedFall) return;
    const uint32_t now = millis();
    if (fallStoreError && !m.fall && now - fallStoreAttempt < 1000) {
        m.fall_code = fall_latched;
        monitor->restore_fall(fall_latched);
        return;
    }
    fallStoreAttempt = now;
    // Recover an unknown store as latched before allowing any clear to be published.
    const uint8_t value = savedFall == UINT8_MAX ? uint8_t(fall_latched) : m.fall_code;
    nvs_handle_t handle;
    auto status = nvs_open(fallNamespace, NVS_READWRITE, &handle);
    if (status == ESP_OK) {
        status = nvs_set_u8(handle, fallKey, value);
        if (status == ESP_OK) status = nvs_commit(handle);
        nvs_close(handle);
    }
    if (status == ESP_OK) savedFall = value;
    else if (!fallStoreError) note("FALL_STORE_WRITE_ERROR kept latched");
    fallStoreError = status != ESP_OK;
    if (fallStoreError || m.fall_code != value) {
        m.fall_code = fall_latched;
        monitor->restore_fall(fall_latched);
    }
}
// Numbered modules are JCC-<year>-<number>; HRS-... numbers stored before 2026-12-15 still load,
// and the hub then stores the JCC number with C:SET_SERIAL.
bool validSerial(const char *s) {
    if (strlen(s) != 13 || (strncmp(s, "JCC-", 4) && strncmp(s, "HRS-", 4)) || s[8] != '-') return false;
    for (int i : {4, 5, 6, 7, 9, 10, 11, 12})
        if (s[i] < '0' || s[i] > '9') return false;
    return true;
}
void loadSerial() {
    nvs_handle_t handle;
    char stored[16]{};
    size_t len = sizeof(stored);
    if (nvs_open(idNamespace, NVS_READONLY, &handle) == ESP_OK) {
        if (nvs_get_str(handle, idKey, stored, &len) != ESP_OK) stored[0] = 0;
        nvs_close(handle);
    }
    if (validSerial(stored)) {
        strcpy(serialNo, stored);
        serialProvisional = false;
    } else {
        const uint64_t mac = ESP.getEfuseMac();
        snprintf(serialNo, sizeof(serialNo), "JCC-%02X%02X%02X", unsigned((mac >> 24) & 0xff),
                 unsigned((mac >> 32) & 0xff), unsigned((mac >> 40) & 0xff));
        serialProvisional = true;
    }
}
bool saveSerial(const char *s) {
    nvs_handle_t handle;
    auto status = nvs_open(idNamespace, NVS_READWRITE, &handle);
    if (status == ESP_OK) {
        status = nvs_set_str(handle, idKey, s);
        if (status == ESP_OK) status = nvs_commit(handle);
        nvs_close(handle);
    }
    if (status != ESP_OK) return false;
    strcpy(serialNo, s);
    serialProvisional = false;
    return true;
}
void emitSummary() {
    char date[11] = "-", clock[9] = "-", heart[8] = "-", breath[8] = "-";
    if (clockSynced) {
        // The host sends local wall-clock milliseconds; convert without newlib time/locale code.
        const int64_t seconds = (clockOffsetMs + esp_timer_get_time()/1000) / 1000;
        const int64_t days = seconds / 86400;
        const int secOfDay = int(seconds % 86400);
        const int64_t z = days + 719468, era = z / 146097;
        const unsigned doe = unsigned(z - era*146097);
        const unsigned yoe = (doe - doe/1460 + doe/36524 - doe/146096) / 365;
        const unsigned doy = doe - (365*yoe + yoe/4 - yoe/100);
        const unsigned mp = (5*doy + 2) / 153;
        const unsigned day = doy - (153*mp + 2)/5 + 1, month = mp < 10 ? mp + 3 : mp - 9;
        const int year = int(yoe + era*400) + (month <= 2);
        snprintf(date, sizeof(date), "%04d-%02u-%02u", year, month, day);
        snprintf(clock, sizeof(clock), "%02d:%02d:%02d", secOfDay/3600, secOfDay/60%60, secOfDay%60);
    }
    const uint32_t now = millis();
    const bool empty = sumPresence == 0;
    if (!empty && sumHeart > 0 && now-sumHeartAt <= vitalsHoldMs)
        snprintf(heart, sizeof(heart), "%d.%d", sumHeart/10, sumHeart%10);
    if (!empty && sumBreath > 0 && now-sumBreathAt <= vitalsHoldMs)
        snprintf(breath, sizeof(breath), "%d.%d", sumBreath/10, sumBreath%10);
    const char *presence = sumPresence > 0 ? "재실" : sumPresence == 0 ? "공실" : "판정중";
    char line[160];
    int n = snprintf(line, sizeof(line), "SUM1,%s,%s,%s,%s,%s,%s,%s", date, clock, serialNo, presence,
                     heart, breath, sumFall ? "낙상의심" : "정상");
    if (n <= 0 || size_t(n)+11 > sizeof(line)) return;
    const auto crc = crc32_ieee(reinterpret_cast<const uint8_t *>(line), size_t(n));
    n += snprintf(line+n, sizeof(line)-n, "*%08lx\n", (unsigned long)crc);
    emit(2, reinterpret_cast<const uint8_t *>(line), uint16_t(n));
}
#endif
uint32_t publishScene(const Measurement &m, const FloorReading &floor, uint32_t accepted, unsigned depth) {
    char line[100];
    const uint32_t elapsed = micros()-accepted;
#ifndef HRS_HIL
    sumPresence = m.presence;
    sumFall = m.fall_code == fall_latched;
    sumHaveScene = true;
#endif
    emitMeasurement(line, snprintf(line, sizeof(line), "BP2,%lu,%d,%d,%lu,%u,%u,%u,%d,%d,%d,%d,%d,%u,%u,%u", (unsigned long)m.frame,
                                   m.presence, m.fall, (unsigned long)elapsed, depth,
                                   unsigned(m.fall_code == fall_latched),
                                   m.fall_code >= fall_cleared_presence ? unsigned(m.fall_code - 1) : 0u,
                                   int(floor.raw_cdb), int(floor.spread_cdb), int(floor.shape_bp), int(floor.excess_bp),
                                   int(floor.hot_cells), unsigned(floor.low_points), unsigned(floor.below_points),
                                   unsigned(floor.standing)));
    return elapsed;
}
void publishVitals(const Measurement &m, uint32_t elapsed, bool dropped) {
    char line[100];
    emitMeasurement(line, snprintf(line, sizeof(line), "BV2,%lu,%d,%d,%lu,%d", (unsigned long)m.frame,
                                   wire_rate(m.rates.heart), wire_rate(m.rates.breath),
                                   (unsigned long)elapsed, int(dropped)));
}
void publishFrame(const DspSlot &slot) {
    const Measurement &m = slot.measurement;
    const uint32_t elapsed = micros()-slot.accepted;
    ++frames;
    worstUs = std::max(worstUs, elapsed);
    workerStack = slot.stack;
    helperStack = slot.helper_stack;
    historyOverruns = slot.overruns;
    historyPeak = slot.peak;
    publishVitals(m, elapsed, false);
#ifndef HRS_HIL
    const int heartRate = wire_rate(m.rates.heart), breathRate = wire_rate(m.rates.breath);
    if (heartRate > 0) { sumHeart = heartRate; sumHeartAt = millis(); }
    if (breathRate > 0) { sumBreath = breathRate; sumBreathAt = millis(); }
#endif
#ifdef HRS_HIL
    if (hilActive) {
        if (hilHaveFrame && m.frame-hilLast != 1) ++hilGaps;
        hilHaveFrame = true;
        hilLast = m.frame;
        char result[256];
        constexpr auto dram = MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL;
        const auto loopStack = uint32_t(uxTaskGetStackHighWaterMark(nullptr));
        const uint32_t stackMin = std::min({slot.stack, loopStack, slot.helper_stack ? slot.helper_stack : UINT32_MAX});
        snprintf(result, sizeof(result), "HI2,%lu,%lu,%u,%u,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu",
                 (unsigned long)m.frame, (unsigned long)elapsed,
                 unsigned(stackMin),
                 unsigned(heap_caps_get_minimum_free_size(dram)),
                 (unsigned long)hilGaps, (unsigned long)(overflows+queueDrops), (unsigned long)badFrames,
                 (unsigned long)slot.overruns, (unsigned long)slot.peak,
                 (unsigned long)slot.stage.spatial, (unsigned long)slot.stage.append, (unsigned long)slot.stage.rank,
                 (unsigned long)slot.stage.breath, (unsigned long)slot.stage.heart,
                 (unsigned long)(slot.stage.iterations[0]+slot.stage.iterations[1]),
                 (unsigned long)slot.front, (unsigned long)slot.work,
                 (unsigned long)queuePeak, (unsigned long)slot.payload_crc,
                 (unsigned long)loopStack, (unsigned long)slot.stack, (unsigned long)slot.helper_stack,
                 (unsigned long)slot.stage.iterations[1]);
        note(result);
    }
#endif
}
void drainResults() {
    if (!pipelineReady) return;
    uint8_t i;
    while (xQueueReceive(doneSlots, &i, 0) == pdTRUE) {
        publishFrame(getSlot(i));
        --queued;
        xQueueSend(freeSlots, &i, 0);
    }
}

void frame(const uint8_t *packet, size_t bytes) {
    if (!pipelineReady) return;
    const uint32_t captureStart = micros();
    drainResults();
    uint8_t i;
    const bool haveSlot = xQueueReceive(freeSlots, &i, 0) == pdTRUE;
    DspSlot *slot = haveSlot ? &getSlot(i) : nullptr;
    Measurement discarded;
    FloorReading floor;
    auto &measurement = slot ? slot->measurement : discarded;
#ifdef HRS_HIL
    hil_trace.spatial = 0;
#endif
    if (!monitor->decode_spatial(packet, bytes, measurement, slot ? &slot->input : nullptr, &floor)) {
        ++badFrames;
        resetInput(false);
        if (haveSlot) xQueueSend(freeSlots, &i, 0);
#ifdef HRS_HIL
        if (hilActive) note("HIL_ERROR invalid TI packet");
#else
        note("RADAR_BAD_FRAME");
#endif
        return;
    }
    const uint32_t f = measurement.frame;
    if (haveRadarFrame && f-lastRadarFrame != 1) {
        ++frameGaps;
        char gap[76];
        snprintf(gap, sizeof(gap), "RADAR_FRAME_GAP previous=%lu received=%lu",
                 (unsigned long)lastRadarFrame, (unsigned long)f);
        note(gap);
    }
    lastRadarFrame = f;
    haveRadarFrame = true;
#ifndef HRS_HIL
    saveFall(measurement);
#endif
    const uint32_t front = publishScene(measurement, floor, captureStart, queued+unsigned(haveSlot));
    worstFrontUs = std::max(worstFrontUs, front);
    if (!slot) {
        ++queueDrops;
        ++streamEpoch;  // Only the worker missed a frame. Do not reset spatial evidence.
        publishVitals(measurement, micros()-captureStart, true);
#ifdef HRS_HIL
        if (hilActive) note("HIL_ERROR DSP queue full");
#else
        note("RADAR_VITALS_QUEUE_FULL");
#endif
        return;
    }
    slot->epoch = streamEpoch;
    slot->clear_metrics = resetWorkerMetrics;
    resetWorkerMetrics = false;
    slot->accepted = captureStart;
    slot->front = front;
#ifdef HRS_HIL
    slot->stage.spatial = hil_trace.spatial;
    slot->payload_crc = crc32_ieee(packet, bytes);
#endif
    queuePeak = std::max(queuePeak, ++queued);
    xQueueSend(workSlots, &i, 0);
}

void finalizePending() {
    size_t pos = 0;
    while (pendingSize - pos >= sizeof(magic)) {
        if (memcmp(pending+pos, magic, sizeof(magic))) {
            ++pos;
            continue;
        }
        if (pendingSize-pos < 40) break;
        unsigned bytes = u32(pending+pos+12);
        if (bytes < 40 || bytes > sizeof(pending)) {
            ++badFrames;
            resetInput(false);
            note("RADAR_BAD_LENGTH");
            ++pos;
            continue;
        }
        if (pendingSize-pos < bytes) break;
        frame(pending+pos, bytes);
#ifdef HRS_HIL
        if (hilFreeRemaining) --hilFreeRemaining;
#else
        emitRaw(pending+pos, bytes);
#endif
        pos += bytes;
    }
    if (pos) {
        pendingSize -= pos;
        memmove(pending, pending+pos, pendingSize);
    }
}
void pumpData() {
    for (unsigned i = 0; i < 4; ++i) {
        unsigned n = takeIngress(pending+pendingSize, sizeof(pending)-pendingSize);
        if (!n) break;
        pendingSize += n;
        finalizePending();
    }
}
void commandLine(const char *s) {
#ifdef HRS_HIL
    if (!strncmp(s, "HIL START ", 10)) {
        hilActive = false;
        const bool forward = !strcmp(s+10, "forward");
        const uint8_t *base = forward ? hil_forward_start : centeredBase;
        const size_t size = forward ? size_t(hil_forward_end-hil_forward_start) : centeredSize;
        Profile next;
        if (!pipelineReady) {
            char result[130];
            snprintf(result, sizeof(result), "HIL_ERROR %s heap=%u largest=%u stage=%u at_fail=%u/%u",
                     profileState, unsigned(ESP.getFreeHeap()), unsigned(ESP.getMaxAllocHeap()),
                     resourceStage, resourceFree, resourceLargest);
            note(result);
            return;
        }
        if ((!forward && strcmp(s+10, "centered")) || queued ||
            !load_partition_profile(base, size, next)) {
            note("HIL_ERROR profile unavailable");
            return;
        }
        profile = next;
        resetInput();
        monitor->restore_fall(fall_normal);  // Explicit HIL fixture reset, never a production reset.
        resetWorkerMetrics = true;
        pendingSize = hilExpected = hilHeaderSize = hilStreamRemaining = hilSegment = hilGaps = overflows = badFrames = worstUs = frames = 0;
        hilFreeRemaining = frameGaps = 0;
        queueDrops = queuePeak = worstFrontUs = historyPeak = historyOverruns = 0;
        hilHaveFrame = false;
        hilActive = true;
        char result[40];
        snprintf(result, sizeof(result), "HIL_READY,%08lx", (unsigned long)u32(base+8));
        note(result);
        return;
    }
    if (hilActive && !strncmp(s, "HIL FRAME ", 10)) {
        char *end = nullptr;
        unsigned long n = strtoul(s+10, &end, 10);
        if (*end || n < 40 || n > sizeof(pending)) {
            note("HIL_ERROR invalid byte count");
            return;
        }
        pendingSize = 0;
        hilExpected = size_t(n);
        hilBegin = millis();
        note("HIL_RX");
        return;
    }
    if (hilActive && !strncmp(s, "HIL STREAM ", 11)) {
        char *end = nullptr;
        unsigned long count = strtoul(s+11, &end, 10);
        unsigned long segment = count;
        if (*end == ' ') segment = strtoul(end+1, &end, 10);
        if (*end || count < 1 || count > 100000 || !segment || count % segment) {
            note("HIL_ERROR invalid stream frame count");
            return;
        }
        pendingSize = 0;
        hilHeaderSize = 0;
        hilStreamRemaining = count;
        hilSegment = segment;
        char result[40];
        snprintf(result, sizeof(result), "HIL_RX,%u", driverRxBytes);
        note(result);
        return;
    }
    if (hilActive && !strncmp(s, "HIL FREE ", 9)) {
        char *end = nullptr;
        const unsigned long count = strtoul(s+9, &end, 10);
        if (*end || count < 1 || count > 100000) {
            note("HIL_ERROR invalid free-running frame count");
            return;
        }
        pendingSize = 0;
        hilFreeRemaining = count;
        char result[40];
        snprintf(result, sizeof(result), "HIL_RXF,%u", driverRxBytes);
        note(result);
        return;
    }
#endif
    if (!strcmp(s, "PING")) {
        note("PONG");
    } else if (!strcmp(s, "RESET_RUN") && uartReady) {
        resetRadar();
        note("VENDOR_RUN_RESET");
#ifndef HRS_HIL
    } else if (!strcmp(s, "C:installationStatus")) {
        char info[414];
        const auto &b = profile.bounds;
        snprintf(info, sizeof(info),
                 "{\"configured\":%s,\"height\":%.9g,\"left\":%.9g,\"right\":%.9g,\"front\":%.9g,\"back\":%.9g,"
                 "\"margin\":%.9g,\"bed_height\":%.9g,\"hrp_crc\":\"%08lx\",\"hrp_sha\":\"%s\",\"profile_sha\":\"%s\"}",
                 installedSha[0] ? "true" : "false", profile.origin[2], b[0], b[1], b[2], b[3], b[4], b[5],
                 (unsigned long)installedCrc, installedSha, SENSOR_PROFILE_SHA256);
        reply("installationStatus", info, true);
    } else if (!strncmp(s, "C:CAPTURE_RAW ", 14)) {
        char *end = nullptr;
        unsigned long n = strtoul(s+14, &end, 10);
        if (end == s+14 || *end || n > 1200 || (n && (!rxTask || !running || rawRemaining))) {
            reply(s+2, "RAW_CAPTURE_UNAVAILABLE", false);
        } else {
            if (n) {
                rawCount = rawGaps = 0;
                rawDeadline = millis() + uint32_t(n)*100 + 5000;
            }
            rawRemaining = unsigned(n);
            char info[78];
            snprintf(info, sizeof(info), "raw_count=%u raw_gaps=%u raw_pending=%u", rawCount, rawGaps, rawRemaining);
            reply(s+2, info, true);
        }
    } else if (!strncmp(s, "C:SET_SERIAL ", 13)) {
        if (!validSerial(s+13)) reply(s+2, "INVALID_SERIAL", false);
        else if (!saveSerial(s+13)) reply(s+2, "STORE_FAILED", false);
        else reply(s+2, serialNo, true);
    } else if (!strcmp(s, "C:serialStatus")) {
        char info[80];
        const uint64_t mac = ESP.getEfuseMac();
        snprintf(info, sizeof(info), "serial=%s provisional=%d time=%s mac=%02X%02X%02X%02X%02X%02X", serialNo,
                 int(serialProvisional), clockSynced ? "synced" : "unsynced",
                 unsigned(mac & 0xff), unsigned((mac >> 8) & 0xff), unsigned((mac >> 16) & 0xff),
                 unsigned((mac >> 24) & 0xff), unsigned((mac >> 32) & 0xff), unsigned((mac >> 40) & 0xff));
        reply("serialStatus", info, true);
    } else if (!strncmp(s, "C:SET_TIME ", 11)) {
        char *end = nullptr;
        const unsigned long long ms = strtoull(s+11, &end, 10);
        if (end == s+11 || *end || ms < 1600000000000ULL || ms > 4102444800000ULL) {
            reply(s+2, "INVALID_TIME", false);
        } else {
            clockOffsetMs = int64_t(ms) - esp_timer_get_time()/1000;
            clockSynced = true;
            reply(s+2, "TIME_SET", true);
        }
    } else if (!strcmp(s, "C:BOOT_WIFI_MODE")) {
        // Wi-Fi mode lives in app1 (firmware/wifi); the PC gateway runs this same processor.
        const auto *wifiApp = esp_partition_find_first(ESP_PARTITION_TYPE_APP, ESP_PARTITION_SUBTYPE_APP_OTA_1, nullptr);
        esp_app_desc_t desc;
        if (!wifiApp || esp_ota_get_partition_description(wifiApp, &desc) != ESP_OK ||
            esp_ota_set_boot_partition(wifiApp) != ESP_OK) {
            reply("BOOT_WIFI_MODE", "WIFI_APP_MISSING", false);
        } else {
            reply("BOOT_WIFI_MODE", "REBOOTING", true);
            Serial.flush();
            delay(300);
            esp_restart();
        }
    } else if (!strcmp(s, "C:FALL_ACK")) {
        if (!pipelineReady || !monitor) {
            reply("FALL_ACK", "NOT_READY", false);
        } else if (monitor->fall_code() != fall_latched) {
            reply("FALL_ACK", "NOT_LATCHED", true);
        } else {
            Measurement ack{};
            ack.fall_code = fall_cleared_manual;
            saveFall(ack);
            if (ack.fall_code == fall_cleared_manual) {
                monitor->restore_fall(fall_cleared_manual);
                reply("FALL_ACK", "CLEARED", true);
            } else reply("FALL_ACK", "STORE_FAILED", false);
        }
#endif
    } else if (!strcmp(s, "C:profileStatus") || !strcmp(s, "C:emptyStatus") ||
               !strcmp(s, "C:patientMonitorStatus")) {
        char info[456];
        constexpr auto dram = MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL;
        snprintf(info, sizeof(info),
                 "HRS_GUI2 state=%s radar=%s frames=%lu bad=%lu overflow=%lu history_overrun=%lu history_peak=%lu "
                 "max_us=%lu dram_free=%u dram_min=%u largest=%u stack_free=%u bt_release=%d gaps=%lu data_rx=%u "
                 "front_us=%lu queue_peak=%lu queue_drop=%lu worker_stack=%lu wire=7 queue_depth=%lu queue_capacity=%u helper_stack=%lu "
                 "rx_fifo=%u rx_full=%u rx_peak=%u rx_stack=%u rx_ring=%u",
                 profileState, running ? "RUN" : "WAIT", (unsigned long)frames, (unsigned long)badFrames,
                 (unsigned long)overflows, (unsigned long)historyOverruns,
                 (unsigned long)historyPeak, (unsigned long)worstUs, unsigned(heap_caps_get_free_size(dram)),
                 unsigned(heap_caps_get_minimum_free_size(dram)),
                 unsigned(heap_caps_get_largest_free_block(dram)),
                 unsigned(uxTaskGetStackHighWaterMark(nullptr)), int(btRelease),
                 (unsigned long)frameGaps, driverRxBytes,
                 (unsigned long)worstFrontUs, (unsigned long)queuePeak, (unsigned long)queueDrops,
                 (unsigned long)workerStack, (unsigned long)queued, slotCount, (unsigned long)helperStack,
                 unsigned(rxFifo.load()), unsigned(rxFull.load()), unsigned(rxPeak.load()), unsigned(rxStack.load()), ingressBytes);
        reply(s+2, info, true);
    } else if (*s) {
        reply("unsupported", "PROVISION_HRP2_OFFLINE", false);
    }
}
} // namespace

void setup() {
    // The Arduino ESP32 core otherwise retains the BT reservation even when
    // this product never initializes Bluetooth. Release before allocating.
    btRelease = esp_bt_mem_release(ESP_BT_MODE_BTDM);
#ifdef HRS_HIL
    if (!startUart(ingressPort, 921600, 1, 3, driverRxBytes, &ingressEvents, 1024, 32)) return;
    note("HIL_BOOT");
#else
    Serial.setRxBufferSize(512);
    Serial.setTxBufferSize(1024);
    Serial.begin(921600);
#endif
    const bool spectrumMemory = workspace.reserve() && spectrumAssistant.reserve();
    if (spectrumMemory) loadProfile();
    else profileState = "SPECTRUM_MEMORY_ERROR";
#ifndef HRS_HIL
    if (monitor) loadFall();
    loadSerial();
    uartReady = startUart(cliPort, 115200, 10, 9, 1024, &cliEvents) &&
                startUart(ingressPort, 921600, UART_PIN_NO_CHANGE, 18, driverRxBytes, &ingressEvents, 0, 32);
#endif
    // Reserve large workspaces and UART rings, then the queue and segmented history.
    delay(20); // Let the SDK finish releasing transient startup allocations.
    // Place the larger history banks first. Small RX banks can use fragmented
    // 1 KiB regions that cannot hold a 2.3 KiB history block.
    if (monitor && reserveHistory() && reserveIngress()) {
        pipelineReady = startPipeline();
    }
#ifdef HRS_HIL
    if (pipelineReady && !startIngress()) {
        profileState = "INGRESS_TASK_ERROR";
        pipelineReady = false;
    }
    note(pipelineReady ? "HRS_HIL2" : profileState);
    if (!pipelineReady) {
        char reason[104];
        snprintf(reason, sizeof(reason), "HIL_RESOURCE stage=%u free=%u largest=%u",
                 resourceStage, resourceFree, resourceLargest);
        note(reason);
    }
#else
    // A new installation can be learned even before a usable HRP2 exists.
    const bool canCapture = pipelineReady || (!monitor && uartReady && reserveIngress());
    if (uartReady && canCapture && !startIngress()) {
        profileState = "INGRESS_TASK_ERROR";
        uartReady = false;
    }
    note(!uartReady ? "UART_INIT_FAILED" : pipelineReady ?
         "HRS_GUI2_READY BP2 BV2 SUM1" : "HRS_GUI2_NO_MEASUREMENTS");
    {
        char id[48];
        snprintf(id, sizeof(id), "HRS_SERIAL %s%s", serialNo, serialProvisional ? " provisional" : "");
        note(id);
    }
    if (uartReady) resetRadar();
#endif
}

void loop() {
    serviceRxFaults();
    drainResults();
#ifdef HRS_HIL
    if (hilFreeRemaining) {
        pumpData();
        drainResults();
        delay(1);
        return;
    }
    while (ingressAvailable()) {
        if (hilStreamRemaining) {
            if (!hilExpected) {
                hilHeaderSize += takeIngress(hilHeader+hilHeaderSize, sizeof(hilHeader)-hilHeaderSize);
                if (hilHeaderSize == sizeof(hilHeader)) {
                    hilHeaderSize = 0;
                    hilExpected = u32(hilHeader);
                    hilExpectedCrc = u32(hilHeader+4);
                    hilBegin = millis();
                    if (hilExpected < 40 || hilExpected > sizeof(pending)) {
                        note("HIL_ERROR invalid stream packet length");
                        hilExpected = hilStreamRemaining = 0;
                    }
                }
            } else {
                pendingSize += takeIngress(pending+pendingSize, hilExpected-pendingSize);
                if (pendingSize == hilExpected) {
                    if (crc32_ieee(pending, pendingSize) == hilExpectedCrc) {
                        char received[36];
                        snprintf(received, sizeof(received), "HIL_ACK,%lu", (unsigned long)u32(pending+20));
                        note(received);
                        frame(pending, pendingSize);
                        --hilStreamRemaining;
                        if (hilStreamRemaining && hilStreamRemaining % hilSegment == 0) resetInput();
                    } else {
                        // Invalid transport bytes have no effect on the Processor.
                        note("HIL_NAK");
                    }
                    hilExpected = pendingSize = 0;
                }
            }
            continue;
        }
        if (hilExpected) {
            pendingSize += takeIngress(pending+pendingSize, hilExpected-pendingSize);
            if (pendingSize == hilExpected) {
                frame(pending, pendingSize);
                hilExpected = pendingSize = 0;
            }
            continue;
        }
        uint8_t incoming;
        if (!takeIngress(&incoming, 1)) break;
        const char c = char(incoming);
#else
    while (Serial.available()) {
        const char c = char(Serial.read());
#endif
        if (c == '\r') continue;
        if (c == '\n') {
            command[commandSize] = 0;
            commandLine(command);
            commandSize = 0;
#ifdef HRS_HIL
            if (hilFreeRemaining) break;
#endif
        } else if (commandSize < sizeof(command)-1) {
            command[commandSize++] = c;
        } else {
            commandSize = 0;
        }
    }
#ifdef HRS_HIL
    if (hilStreamRemaining && hilExpected && millis()-hilBegin > 400) {
        hilExpected = pendingSize = hilHeaderSize = 0;
        note("HIL_NAK");
    } else if (hilExpected && millis()-hilBegin > 1500) {
        char result[78];
        snprintf(result, sizeof(result), "HIL_ERROR receive timeout (%u/%u)",
                 unsigned(pendingSize), unsigned(hilExpected));
        hilExpected = pendingSize = 0;
        note(result);
    }
#endif
    if (uartReady) {
        pumpCli();
        if (rxTask) pumpData();
        autoConfig();
    }
    drainResults();
#ifndef HRS_HIL
    if (pipelineReady && sumHaveScene && millis()-sumLastAt >= 1000) {
        const uint32_t now = millis();
        sumLastAt = now-sumLastAt < 2000 ? sumLastAt+1000 : now;
        emitSummary();
    }
#endif
    delay(1);
}
