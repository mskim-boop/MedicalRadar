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
// Frame gaps (10 frames/s): occupancy survives up to max_kept_gap lost frames (30 s);
// the vital-sign wave and one-minute averages bridge up to bridged_gap (3 s).
constexpr uint32_t max_kept_gap = 300, bridged_gap = 30;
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
struct FloorReading {
    int16_t raw_cdb = -1, spread_cdb = -1;
    bool monitor_empty = false;
    int16_t shape_bp = -1, excess_bp = -1, hot_cells = -1;
    uint16_t low_points = 0, below_points = 0;
    bool standing = false;
    bool quiet_5s = false; // Full-resolution spread is strictly below the GUI limit.
};
// Evaluate the same raw floor signal as the GUI, independently of its event
// enable gate. The raw number and all point/shape fields remain diagnostics.
struct FloorTrace {
    static constexpr double quiet_limit_db = .25;
    double db[11]{};
    uint8_t next = 0, count = 0;
    void reset() { next = count = 0; }
    FloorReading add(double raw_db);
};
struct SpatialResult {
    int presence = -1, fall = 0;
    uint8_t fall_code = 0;
    FloorReading floor;
};
// Code 4 was a departure clear that is no longer produced; it now means the person stood up.
// Codes stay 0-5: the Wi-Fi module and the COM3 firmware accept only those in SET_FALL and NVS.
enum FallCode : uint8_t { fall_normal = 0, fall_latched = 1, fall_cleared_presence = 2,
                         fall_cleared_floor = 3, fall_cleared_standing = 4,
                         fall_cleared_manual = 5 };
// Code survives stream resets. Evidence must be collected again after any unknown/gap.
// A person seen standing within 12 s of the alert (3 frames) got up: getting out of bed reads
// like a fall until they stand (HRS-2026-0003, 2026-12-14 15:18:06: standing 5.5 s later, back
// in bed 33 s later). The alert itself is not delayed. A latch restored from storage has no
// known start, so standing never clears it.
struct FallLatch {
    static constexpr uint8_t standing_window = 120, standing_needed = 3;
    uint8_t code = fall_normal, quiet_maps = 0, since_event = standing_window, standing_frames = 0;
    uint16_t keep = 0; // frames a side-of-bed alarm (sensitivity 4) stays up although the bed is occupied
    void break_evidence() { quiet_maps = 0; }
    void restore(uint8_t saved) {
        code = saved;
        keep = 0;
        break_evidence();
        since_event = standing_window;
        standing_frames = 0;
    }
    uint8_t update(bool event, int presence, const FloorReading &floor, bool map_updated,
                   uint16_t keep_frames = 0) {
        if (event) { restore(fall_latched); since_event = 0; keep = keep_frames; return code; }
        if (code != fall_latched) return code;
        if (keep) { --keep; return code; }
        if (since_event < standing_window) {
            ++since_event;
            if (floor.standing && ++standing_frames == standing_needed) {
                restore(fall_cleared_standing);
                return code;
            }
        }
        if (presence == 1) restore(fall_cleared_presence); // Wait only for the GUI's own occupancy confirmation.
        else if (map_updated) {
            if (!floor.quiet_5s) break_evidence();
            else if (++quiet_maps == 5) restore(fall_cleared_floor); // Two seconds from first quiet window to last.
        }
        return code;
    }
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
    bool soft_broken = false;
    bool started = false;
    uint32_t last = 0, start = 0, height_since = 0, last_height = 0, anchor_frame = 0, local_frame = 0;
    // The last frame the bed was occupied (a stirring bed within a minute is the same occupant),
    // and the last one its occupant moved it (a still sleeper is held 30 s past that).
    static constexpr uint32_t recent_occupant_frames = 600, still_sleeper_frames = 300;
    uint32_t last_occupied = 0, last_bed_motion = 0;
    bool recent_occupant = false;
    uint32_t on_bed_frames = 0; // one bit per frame: a point 0.3-1 m over the bed (newest = bit 0)
    // One bit per frame: a point at floor level (-0.25 to 0.5 m) anywhere off the bed. A floor
    // fall of a ceiling sensor needs such points in 10 of the last 3 s of frames; a floor alarm
    // without them waits up to 5 s for them. JCC-2026-0003 2026-12-25 09:41:22: the patient got up
    // and walked off, the floor power swung with no floor-level point for 30 s, a false fall.
    uint32_t floor_low_frames = 0, fall_wait_since = 0;
    bool fall_waiting = false;
    double margin = 0, floor_power = 0;
    int16_t floor_shape_bp = -1, floor_excess_bp = -1, floor_hot_cells = -1;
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
    FloorTrace floor_trace{};
    FallLatch fall_latch{};
    // Fall sensitivity, set per bed by the hub ('L' record; 1 = the validated detector).
    // 2: the bed reads empty after 1.5 s (not 3 s) and the floor test uses 2.5 s (not 5 s).
    // 3: 2 + someone at floor level beside the bed for 1 s (low points or floor-bin motion).
    // 4: 3 + someone lying at a long side of the bed (mean position within 15 cm of the side
    //    in 20 of 3 s of frames) also raises a fall, at most once a minute.
    // Levels 2-4 were made for demonstrations: on 36 recorded site hours level 1 raised 52
    // falls, level 2 61, level 3 106, and level 4 a side alarm about every minute of sleep.
    int level = 1;
    double fdb[12]{};
    uint32_t ffr[12]{};
    uint8_t fnext = 0, fcount = 0;
    bool falerted = false, l3alerted = false;
    uint32_t floor_bits = 0, edge_bits = 0, last_edge = 0;
    bool edge_any = false, edge_event = false;
    int fast_update(uint32_t, double, bool);
    int bed_side(const uint8_t *, size_t) const;
    bool bed_motion() const;
    bool bed_reflects() const;
    bool floor_moves() const;
    bool bed_point(const uint8_t *, size_t) const;
    bool floor_level_point(const uint8_t *, size_t) const;
    void classify(const IQ &);
    void accumulate_map(const IQ &);
    bool compute_local(uint32_t);
    bool select_echo(uint32_t, bool);
    bool sharp_echo(int) const;
    bool standing(const uint8_t *, size_t) const;
    void floor_points(const uint8_t *, size_t, FloorReading &) const;

  public:
    explicit Spatial(const Profile &);
    bool initialized() const { return p.raised.size == 0 || bool(raised); }
    SpatialResult step(uint32_t, const IQ *, const uint8_t *, size_t);
    void restore_fall(uint8_t code) { fall_latch.restore(code); }
    void set_fall_level(int value) { level = value < 1 ? 1 : value > 4 ? 4 : value; }
    int fall_level() const { return level; }
    uint8_t fall_code() const { return fall_latch.code; }
    void break_stream();
    // The hub saw a lost transport record. Decide at the next frame: a short frame gap is
    // handled like any other gap (occupancy kept), a long or backwards one breaks the stream.
    void soft_break() { soft_broken = true; }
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
    static_assert(window % block_rows == 0, "evaluation must only read complete blocks");
    static constexpr unsigned blocks = window / block_rows, low_bytes = (low_paths + 3) / 4;
#if defined(__XTENSA__) || defined(ESP_PLATFORM) || defined(ARDUINO)
    static constexpr unsigned raw_bytes = 81920;
#else
    // A PC hub engine is not short of memory. A strong, lively echo can need more than the
    // module's 80 KiB for 40 s of compressed I/Q; an overrun restarts the vital-sign wave.
    static constexpr unsigned raw_bytes = 327680;
#endif
    // Rebalance 8 KiB into spare instruction-RAM space to accommodate the
    // two spectral contexts while keeping the same total history capacity.
    static constexpr unsigned iram_words = 17408, dram_words = raw_bytes / sizeof(uint32_t) - iram_words;
    // Small startup allocations fit between the ESP32 scheduler and UART
    // regions. Large total free heap does not imply three large free blocks.
    static constexpr unsigned bank_blocks = 1, banks = blocks / bank_blocks;
    static_assert(blocks % bank_blocks == 0, "complete history banks");
    static_assert(high_paths * 2 * (5 + block_rows*16) <= UINT16_MAX, "I/Q bit-offset capacity");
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
    bool have_heat = false, occupied = false, have_last = false, soft_broken = false;
    uint32_t last_heat = 0, last = 0, since = 0, second = UINT32_MAX;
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
    void quantize_phase(HistoryStorage::Block &);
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
    void soft_break() { soft_broken = true; }
};
bool breathing_peak(SpectrumWorkspace &, const Samples &phase, double &hz, double &strength);
bool cardiac_peak(SpectrumWorkspace &, const Samples &phase, double breath, double &hz, double &strength);
} // namespace hrs
