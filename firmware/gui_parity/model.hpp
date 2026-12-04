#pragma once
#include "../src/empty_power_fall.h"
#include <algorithm>
#include <array>
#include <cmath>
#include <complex>
#include <cstdint>
#include <limits>
#include <memory>
#include <cstring>
#include <vector>

namespace hrs {
constexpr int antennas = 12, bins = 34, first_bin = 4, window = 400;
constexpr double range_step = 0.09384014489020331;
using Complex = std::complex<double>;
using Beam = std::complex<float>;
struct IQSample {
    int16_t im, re;
    Complex value() const {
        return {double(re), double(im)};
    }
};
static_assert(sizeof(IQSample) == 4, "wire I/Q sample is two 16-bit integers");
using IQ = std::array<IQSample, 128 * antennas>;
using Point = std::array<float, 4>;
using Vec3 = std::array<double, 3>;
using MaskKey = std::array<int32_t, 3>;
// Profiles are read directly from immutable, memory-mapped flash. Copy scalars
// rather than dereferencing possibly unaligned or untyped serialized bytes.
template <class T> struct ProfileArray {
    const uint8_t *data = nullptr;
    size_t size = 0;
    T operator[](size_t i) const {
        T value;
        std::memcpy(&value, data + i * sizeof(T), sizeof(T));
        return value;
    }
};
struct Profile {
    bool ready = false, ceiling = false, has_empty = false;
    static constexpr int directions = 508;
    static constexpr size_t ceiling_raised_limit = 512;
    std::array<double, 6> bounds{}; // left, right, front, back, margin, height
    Vec3 origin{};
    std::array<double, 9> rotation{};
    std::array<double, bins * 2> center{}, scale{};
    std::array<double, bins> motion_max{};
    double power_empty = 0, power_present = 0, motion_empty = 0;
    ProfileArray<Beam> steering;
    ProfileArray<float> baseline;
    float baseline_median = 0;
    ProfileArray<uint16_t> floor, raised, neighbors;
    ProfileArray<uint32_t> offsets;
    ProfileArray<MaskKey> masked;
};
bool load_profile(const uint8_t *, size_t, Profile &);
struct SpatialResult {
    int presence = -1, fall = 0;
};
class Spatial {
    const Profile &p;
    std::array<std::array<int32_t, 2>, bins * antennas> sums{};
    std::array<double, bins> energy{}, motion{};
    std::array<int8_t, 3> votes{};
    unsigned vote_count = 0;
    int raw = -1, occ_count = 0, beam_count = 0, anchor = -1;
    bool have_motion = false, have_frame = false, has_map = false, previous_echo = false;
    bool local_echo = false, strong_anchor = false, occupied = false, has_height_since = false;
    bool started = false;
    uint32_t last = 0, start = 0, height_since = 0, last_height = 0, anchor_frame = 0, local_frame = 0;
    double margin = 0, floor_power = 0;
    std::array<std::array<IQSample, bins * antennas>, 4> beam_history;
    struct Covariance {
        std::array<float, 40> corr;
        double floor_sum;
        float dc, peak;
        unsigned floor_at, floor_end, raised_at, raised_end;
        bool full;
    };
    std::array<Covariance, bins> covariance;
    struct RaisedScratch {
        float power, excess;
        uint8_t valid, support[2];
    };
    std::unique_ptr<RaisedScratch[]> raised;
    unsigned support_count = 0, support_slot = 0;
    HrsEmptyPower alarm{};
    bool bed_motion() const;
    void classify(const IQ &);
    void accumulate_map(const IQ &);
    bool compute_local(uint32_t);
    bool select_echo(uint32_t, bool);
    bool standing(const uint8_t *, size_t) const;

  public:
    explicit Spatial(const Profile &);
    bool initialized() const { return p.raised.size == 0 || bool(raised); }
    SpatialResult step(uint32_t, const IQ *, const uint8_t *, size_t);
    void break_stream();
};
struct Peak {
    double distance, hz, strength;
    int channel;
};
struct Rates {
    double heart = NAN, breath = NAN;
};
struct Signature {
    double distance = NAN, hz = NAN;
};
struct Track {
    Signature position, pending;
    uint32_t measured = 0, pending_since = 0;
    double rate = NAN;
    bool held = false;
    bool fresh(uint32_t f) const {
        return std::isfinite(rate) && f - measured <= 20;
    }
    Signature preferred(uint32_t f) const {
        return fresh(f) ? position : pending;
    }
    void observe(uint32_t, Signature, bool, double);
};
using Samples = std::array<float, window>;
struct SpectrumFft {
    std::array<Beam, 2048> cells;
    void (*lock)() = nullptr;
    void (*unlock)() = nullptr;
    struct Lease {
        SpectrumFft &owner;
        explicit Lease(SpectrumFft &value) : owner(value) { if (owner.lock) owner.lock(); }
        ~Lease() { if (owner.unlock) owner.unlock(); }
        Beam *data() { return owner.cells.data(); }
    };
};
struct SpectrumWorkspace {
    struct Vmd {
        std::array<Beam, window> input;
        std::array<float, window> power;
        std::array<std::array<float, window>, 3> gains;
    };
    SpectrumFft &fft;
    std::unique_ptr<Vmd> vmd;
    Samples filtered, selected;
    std::array<float, 453> scratch; // filtfilt padding or periodogram band
    explicit SpectrumWorkspace(SpectrumFft &buffer) : fft(buffer) {}
    bool reserve() { vmd.reset(new(std::nothrow) Vmd); return bool(vmd); }
};
struct SpectralResult { double hz = NAN, strength = 0; bool found = false; };
class SpectrumAssistant {
  public:
    virtual Samples *acquire() = 0;
    virtual void start(bool heart, double breath, SpectralResult &) = 0;
    virtual void finish() = 0;
};
// The ESP32 shim backs these aligned words with IRAM. Access is deliberately
// through volatile uint32_t, never bytes or floating-point loads.
struct HistoryStorage {
    static constexpr unsigned paths = 33 * antennas, block_rows = 20, high_rows = 8;
    static constexpr unsigned high_paths = high_rows * antennas, low_paths = paths - high_paths;
    static constexpr unsigned blocks = window / block_rows + 1, low_bytes = (low_paths + 3) / 4;
    static constexpr unsigned raw_bytes = 81920;
    // Rebalance 8 KiB into spare instruction-RAM space to accommodate the
    // two spectral contexts while keeping the same total history capacity.
    static constexpr unsigned iram_words = 17408, dram_words = raw_bytes / sizeof(uint32_t) - iram_words;
    // Small startup allocations fit between the ESP32 scheduler and UART
    // regions. Large total free heap does not imply three large free blocks.
    static constexpr unsigned bank_blocks = 1, banks = blocks / bank_blocks;
    static_assert(blocks % bank_blocks == 0, "complete history banks");
    static_assert(high_paths * 2 * (4 + block_rows*16) <= UINT16_MAX, "Rice bit-offset capacity");
    struct Block {
        std::array<std::array<uint8_t, low_bytes>, block_rows> phase;
        std::array<uint8_t, low_paths> base, width;
        unsigned high_first = 0;
        uint32_t raw_start = 0, raw_bits = 0;
        std::array<uint16_t, high_paths> raw_offset;
    };
    volatile uint32_t *iram;
    uint32_t *dram;
    std::array<Block *, banks> bank{};
    Block &block(unsigned i) const { return bank[i / bank_blocks][i % bank_blocks]; }
    volatile uint32_t &word(unsigned i) { return i < dram_words ? dram[i] : iram[i - dram_words]; }
    uint32_t word(unsigned i) const { return i < dram_words ? dram[i] : iram[i - dram_words]; }
};
// The real-time queue holds only the exact GUI vital paths and the
// whole-IQ noise medians. Bed/spatial analysis already consumed the full TI packet.
struct VitalInput {
    std::array<IQSample, HistoryStorage::paths> signal;
    std::array<float, antennas> noise;
};
class Vitals {
    SpectrumWorkspace &spectrum;
    HistoryStorage &storage;
    SpectrumAssistant *assistant = nullptr;
    std::array<SpectralResult, 4 * antennas> spectral_results;
    static constexpr unsigned paths = HistoryStorage::paths, tail = 50, blocks = HistoryStorage::blocks;
    static constexpr unsigned block_rows = HistoryStorage::block_rows, high_rows = HistoryStorage::high_rows;
    static constexpr unsigned high_paths = HistoryStorage::high_paths, low_paths = HistoryStorage::low_paths;
    static constexpr unsigned raw_bytes = HistoryStorage::raw_bytes;
    std::array<std::array<IQSample, high_paths>, block_rows> current_high;
    std::array<std::array<uint8_t, low_paths>, block_rows> current_low;
    std::array<std::array<uint8_t, paths>, tail> amplitude;
    std::array<std::array<float, antennas>, tail> recent_noise;
    std::array<double, paths> rank;
    std::array<bool, paths> rank_final;
    Samples candidate_phase;
    unsigned history_rows = 0, next_tail = 0;
    unsigned work_row = 0, work_block = 0;
    uint32_t raw_end = 0, raw_used = 0, peak_raw = 0, history_overruns = 0;
    bool have_heat = false, evaluated = false, occupied = false, have_last = false;
    uint32_t last_heat = 0, last_eval = 0, last = 0, since = 0, second = UINT32_MAX;
    Track hr, rr;
    Rates instantaneous, displayed;
    bool hr_held = false, rr_held = false;
    struct MinuteRow {
        uint32_t frame;
        Rates rate;
    };
    std::array<MinuteRow, 61> minute;
    unsigned minute_count = 0, minute_next = 0;
    void append(const VitalInput &);
    bool seal();
    void put_bits(uint32_t &at, uint32_t value, unsigned n);
    uint32_t get_bits(uint32_t &at, unsigned n) const;
    void read_path(unsigned path, float *phase, double *amp, bool tail_only = false) const;
    unsigned choose_high(const VitalInput &) const;
    void evaluate(uint32_t);
    void clear_wave();
    void update_wave(uint32_t, const VitalInput *);

  public:
    Vitals(SpectrumWorkspace &work, HistoryStorage &history) : spectrum(work), storage(history) {}
    void set_assistant(SpectrumAssistant *value) { assistant = value; }
    static void prepare(const IQ &, VitalInput &);
    Rates step(uint32_t, const VitalInput *, int);
    uint32_t history_overflow_count() const { return history_overruns; }
    uint32_t peak_history_bytes() const { return (peak_raw + 7) / 8; }
    void clear_history_metrics() { peak_raw = history_overruns = 0; }
    void break_stream() {
        clear_wave();
        have_last = occupied = false;
        minute_count = minute_next = 0;
        displayed = {};
        second = UINT32_MAX;
    }
};
bool breathing_peak(SpectrumWorkspace &, const Samples &phase, double &hz, double &strength);
bool cardiac_peak(SpectrumWorkspace &, const Samples &phase, double breath, double &hz, double &strength);
} // namespace hrs
