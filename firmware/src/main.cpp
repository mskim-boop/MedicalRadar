#include <Arduino.h>
#include <driver/uart.h>
#include <esp_heap_caps.h>
#include <esp_bt.h>
#include <esp_partition.h>
#include <freertos/semphr.h>
#include <memory>
#include <new>
#include "../gui_parity/processor.hpp"
#include "../gui_parity/hil_trace.hpp"
#include "sensor_profile.h"

#ifdef HRS_HIL
namespace hrs { HilTrace hil_trace{}; }
extern "C" const uint8_t hil_forward_start[], hil_forward_end[];
#endif

size_t getArduinoLoopTaskStackSize() { return 10240; }

namespace {
using namespace hrs;
constexpr uart_port_t cliPort = UART_NUM_1, dataPort = UART_NUM_2;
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
int dataRxCapacity = 8192;
esp_err_t btRelease = ESP_FAIL;
QueueHandle_t cliEvents, dataEvents;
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
size_t hilRxCapacity = 8192;
uint32_t hilExpectedCrc = 0;
uint8_t hilHeader[8];
size_t hilHeaderSize = 0;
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
    static constexpr size_t stackBytes = 7168;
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
    Serial.write(header, sizeof(header));
    Serial.write(data, size);
}
void note(const char *msg) {
    emit(0, reinterpret_cast<const uint8_t *>(msg), strlen(msg));
}
void reply(const char *cmd, const char *line, bool ok) {
    char out[448];
    int n = snprintf(out, sizeof(out), "%s\r\n%s\n%s\nmmwDemo:/>\n",
                     cmd, line, ok ? "Done" : "Error -1");
    if (n > 0 && size_t(n) < sizeof(out))
        emit(1, reinterpret_cast<const uint8_t *>(out), uint16_t(n));
}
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

void resetInput() {
    haveRadarFrame = false;
    ++streamEpoch;
    if (monitor) monitor->reset_spatial();
}
void disconnectStream() {
    pendingSize = 0;
    resetInput();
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
    uart_flush_input(dataPort);
    boot = millis();
    configIndex = 0;
    cliReplySize = 0;
    waiting = false;
}
bool startUart(uart_port_t port, int baud, int tx, int rx, int bytes, QueueHandle_t *events) {
    uart_config_t cfg{};
    cfg.baud_rate = baud;
    cfg.data_bits = UART_DATA_8_BITS;
    cfg.parity = UART_PARITY_DISABLE;
    cfg.stop_bits = UART_STOP_BITS_1;
    cfg.flow_ctrl = UART_HW_FLOWCTRL_DISABLE;
    cfg.source_clk = UART_SCLK_APB;
    return uart_param_config(port, &cfg) == ESP_OK &&
           uart_set_pin(port, tx, rx, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE) == ESP_OK &&
           uart_driver_install(port, bytes, 0, 8, events, 0) == ESP_OK;
}
void readEvents(uart_port_t port, QueueHandle_t events) {
    uart_event_t event;
    while (xQueueReceive(events, &event, 0) == pdTRUE) {
        if (event.type == UART_FIFO_OVF || event.type == UART_BUFFER_FULL) {
            ++overflows;
            uart_flush_input(port);
            xQueueReset(events);
            if (port == dataPort) disconnectStream();
            note(port == cliPort ? "CLI_OVERFLOW" : "DATA_OVERFLOW");
        } else if (port == dataPort && (event.type == UART_FRAME_ERR || event.type == UART_PARITY_ERR)) {
            ++badFrames;
            disconnectStream();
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
    readEvents(cliPort, cliEvents);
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
uint32_t publishScene(const Measurement &m, uint32_t accepted, unsigned depth) {
    char line[100];
    const uint32_t elapsed = micros()-accepted;
    emitMeasurement(line, snprintf(line, sizeof(line), "BP2,%lu,%d,%d,%lu,%u", (unsigned long)m.frame,
                                   m.presence, m.fall, (unsigned long)elapsed, depth));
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
    auto &measurement = slot ? slot->measurement : discarded;
#ifdef HRS_HIL
    hil_trace.spatial = 0;
#endif
    if (!monitor->decode_spatial(packet, bytes, measurement, slot ? &slot->input : nullptr)) {
        ++badFrames;
        resetInput();
        if (haveSlot) xQueueSend(freeSlots, &i, 0);
#ifdef HRS_HIL
        if (hilActive) note("HIL_ERROR invalid TI packet");
#else
        note("RADAR_BAD_FRAME");
#endif
        return;
    }
#ifndef HRS_HIL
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
#endif
    const uint32_t front = publishScene(measurement, captureStart, queued+unsigned(haveSlot));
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
            resetInput();
            note("RADAR_BAD_LENGTH");
            ++pos;
            continue;
        }
        if (pendingSize-pos < bytes) break;
        frame(pending+pos, bytes);
        pos += bytes;
    }
    if (pos) {
        pendingSize -= pos;
        memmove(pending, pending+pos, pendingSize);
    }
}
void pumpData() {
    readEvents(dataPort, dataEvents);
    for (unsigned i = 0; i < 4; ++i) {
        int n = uart_read_bytes(dataPort, pending+pendingSize, sizeof(pending)-pendingSize, 0);
        if (n <= 0) break;
        pendingSize += size_t(n);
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
        resetWorkerMetrics = true;
        pendingSize = hilExpected = hilHeaderSize = hilStreamRemaining = hilSegment = hilGaps = overflows = badFrames = worstUs = frames = 0;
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
        snprintf(result, sizeof(result), "HIL_RX,%u", unsigned(hilRxCapacity));
        note(result);
        return;
    }
#endif
    if (!strcmp(s, "PING")) {
        note("PONG");
    } else if (!strcmp(s, "RESET_RUN") && uartReady) {
        resetRadar();
        note("VENDOR_RUN_RESET");
    } else if (!strcmp(s, "C:profileStatus") || !strcmp(s, "C:emptyStatus") ||
               !strcmp(s, "C:patientMonitorStatus")) {
        char info[370];
        constexpr auto dram = MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL;
        snprintf(info, sizeof(info),
                 "HRS_GUI2 state=%s radar=%s frames=%lu bad=%lu overflow=%lu history_overrun=%lu history_peak=%lu "
                 "max_us=%lu dram_free=%u dram_min=%u largest=%u stack_free=%u bt_release=%d gaps=%lu data_rx=%d "
                 "front_us=%lu queue_peak=%lu queue_drop=%lu worker_stack=%lu wire=2 queue_depth=%lu queue_capacity=%u helper_stack=%lu",
                 profileState, running ? "RUN" : "WAIT", (unsigned long)frames, (unsigned long)badFrames,
                 (unsigned long)overflows, (unsigned long)historyOverruns,
                 (unsigned long)historyPeak, (unsigned long)worstUs, unsigned(heap_caps_get_free_size(dram)),
                 unsigned(heap_caps_get_minimum_free_size(dram)),
                 unsigned(heap_caps_get_largest_free_block(dram)),
                 unsigned(uxTaskGetStackHighWaterMark(nullptr)), int(btRelease),
                 (unsigned long)frameGaps, dataRxCapacity,
                 (unsigned long)worstFrontUs, (unsigned long)queuePeak, (unsigned long)queueDrops,
                 (unsigned long)workerStack, (unsigned long)queued, slotCount, (unsigned long)helperStack);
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
    hilRxCapacity = 8192;
    Serial.setRxBufferSize(hilRxCapacity);
#else
    Serial.setRxBufferSize(512);
#endif
    Serial.setTxBufferSize(1024);
    Serial.begin(921600);
#ifdef HRS_HIL
    note("HIL_BOOT");
#endif
    const bool spectrumMemory = workspace.reserve() && spectrumAssistant.reserve();
    if (spectrumMemory) loadProfile();
    else profileState = "SPECTRUM_MEMORY_ERROR";
#ifndef HRS_HIL
    // A dedicated input core drains this ring while DSP is busy.
    uartReady = startUart(cliPort, 115200, 10, 9, 1024, &cliEvents) &&
                startUart(dataPort, 921600, UART_PIN_NO_CHANGE, 18, dataRxCapacity, &dataEvents);
#endif
    // Reserve large workspaces and UART rings, then the queue and segmented history.
    delay(20); // Let the SDK finish releasing transient startup allocations.
    if (monitor && reserveHistory()) {
        pipelineReady = startPipeline();
    }
#ifdef HRS_HIL
    note(pipelineReady ? "HRS_HIL2" : profileState);
#else
    note(!uartReady ? "UART_INIT_FAILED" : pipelineReady ?
         "HRS_GUI2_READY BP2 BV2" : "HRS_GUI2_NO_MEASUREMENTS");
    if (uartReady) resetRadar();
#endif
}

void loop() {
    drainResults();
    while (Serial.available()) {
#ifdef HRS_HIL
        if (hilStreamRemaining) {
            if (!hilExpected) {
                auto n = std::min(size_t(Serial.available()), sizeof(hilHeader)-hilHeaderSize);
                hilHeaderSize += Serial.readBytes(hilHeader+hilHeaderSize, n);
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
                auto n = std::min(size_t(Serial.available()), hilExpected-pendingSize);
                pendingSize += Serial.readBytes(pending+pendingSize, n);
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
            auto count = std::min(size_t(Serial.available()), hilExpected-pendingSize);
            pendingSize += Serial.readBytes(pending+pendingSize, count);
            if (pendingSize == hilExpected) {
                frame(pending, pendingSize);
                hilExpected = pendingSize = 0;
            }
            continue;
        }
#endif
        const char c = char(Serial.read());
        if (c == '\r') continue;
        if (c == '\n') {
            command[commandSize] = 0;
            commandLine(command);
            commandSize = 0;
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
        pumpData();
        autoConfig();
    }
    drainResults();
    delay(1);
}
