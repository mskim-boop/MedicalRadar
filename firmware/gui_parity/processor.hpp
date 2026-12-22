#pragma once
#include "model.hpp"

namespace hrs {
uint32_t crc32_ieee(const uint8_t *, size_t);
int wire_rate(double value);
bool load_partition_profile(const uint8_t *, size_t, Profile &);

struct Measurement {
    uint32_t frame;
    int presence; // -1 unknown, 0 empty, 1 present
    int fall;     // event on this frame
    uint8_t fall_code; // FallCode, separate from the GUI-equivalent event.
    Rates rates;  // NaN represents an unavailable measurement
};

// Construct once with a completed installation profile that outlives this processor.
// Feed complete little-endian TI UART packets in arrival order. All state is per instance.
class Processor {
    std::unique_ptr<Vitals> vitals;
    std::unique_ptr<Spatial> spatial;
    IQ iq;

  public:
    static constexpr size_t max_packet = 16 * 1024;
    Processor(const Profile &profile, SpectrumWorkspace &work, HistoryStorage &history)
        : vitals(new(std::nothrow) Vitals(work, history)), spatial(new(std::nothrow) Spatial(profile)) {}
    bool initialized() const { return vitals && spatial && spatial->initialized(); }
    void set_spectrum_assistant(SpectrumAssistant *value) { vitals->set_assistant(value); }
    bool decode_spatial(const uint8_t *, size_t, Measurement &, VitalInput *, FloorReading * = nullptr);
    void measure_vitals(Measurement &m, const VitalInput &input) {
        m.rates = vitals->step(m.frame, m.presence == 1 ? &input : nullptr, m.presence);
    }
    bool process_packet(const uint8_t *packet, size_t size, Measurement &out);
    uint32_t history_overflow_count() const { return vitals->history_overflow_count(); }
    uint32_t peak_history_bytes() const { return vitals->peak_history_bytes(); }
    void break_stream() { spatial->break_stream(); vitals->break_stream(); }
    void reset_spatial() { spatial->break_stream(); }
    void soft_break() { spatial->soft_break(); vitals->soft_break(); }
    void restore_fall(uint8_t code) { spatial->restore_fall(code); }
    void set_fall_level(int level) { spatial->set_fall_level(level); }
    uint8_t fall_code() const { return spatial->fall_code(); }
    void reset_vitals(bool clear_metrics) {
        vitals->break_stream();
        if (clear_metrics) vitals->clear_history_metrics();
    }
};
} // namespace hrs
