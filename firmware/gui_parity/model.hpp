#pragma once
#include "../src/empty_power_fall.h"
#include <algorithm>
#include <array>
#include <cmath>
#include <complex>
#include <cstdint>
#include <deque>
#include <limits>
#include <memory>
#include <set>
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
struct Profile {
    bool ready = false, ceiling = false, has_empty = false;
    int directions = 0;
    std::array<double, 6> bounds{}; // left, right, front, back, margin, height
    Vec3 origin{};
    std::array<double, 9> rotation{};
    std::array<double, bins * 2> center{}, scale{};
    std::array<double, bins> motion_max{};
    double power_empty = 0, power_present = 0, motion_empty = 0;
    std::vector<Beam> steering;
    std::vector<float> baseline;
    float baseline_median = 0;
    std::vector<int32_t> floor, bed, raised;
    std::vector<Vec3> raised_xyz;
    std::set<MaskKey> masked;
};
struct SpatialResult {
    int presence = -1, fall = 0;
};
class Spatial {
    const Profile &p;
    std::array<Complex, bins * antennas> sums{};
    std::array<double, bins> energy{}, motion{};
    std::deque<int> votes;
    int raw = -1, occ_count = 0, beam_count = 0, anchor = -1;
    bool have_motion = false, have_frame = false, has_map = false, previous_echo = false;
    bool local_echo = false, strong_anchor = false, occupied = false, has_height_since = false;
    bool started = false;
    uint32_t last = 0, start = 0, height_since = 0, last_height = 0, anchor_frame = 0, local_frame = 0;
    double margin = 0, floor_power = 0;
    std::vector<float> power, excess;
    std::vector<std::vector<int>> neighbors;
    std::deque<std::vector<uint8_t>> support;
    HrsEmptyPower alarm{};
    bool bed_motion() const;
    void classify(const IQ &);
    void accumulate_map(const IQ &);
    bool compute_local(uint32_t);
    bool select_echo(uint32_t, bool);
    bool standing(const std::vector<Point> &) const;

  public:
    explicit Spatial(const Profile &);
    SpatialResult step(uint32_t, const IQ *, const std::vector<Point> &);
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
using Channels = std::array<IQSample, 33 * antennas>;
struct SignalFrame {
    std::shared_ptr<const Channels> left, right;
    double fraction = 0;
    Complex at(size_t i) const {
        Complex z = (*left)[i].value();
        return right ? z + ((*right)[i].value() - z) * fraction : z;
    }
};
class Vitals {
    std::deque<SignalFrame> history;
    std::deque<std::array<double, antennas>> recent_noise;
    std::deque<uint32_t> filled;
    IQ previous_iq{};
    bool have_heat = false, evaluated = false, occupied = false, have_last = false;
    uint32_t last_heat = 0, last_eval = 0, last = 0, since = 0, second = UINT32_MAX;
    Track hr, rr;
    Rates instantaneous, displayed;
    bool hr_held = false, rr_held = false;
    struct MinuteRow {
        uint32_t frame;
        Rates rate;
    };
    std::deque<MinuteRow> minute;
    void append(const IQ &, SignalFrame);
    void evaluate(uint32_t);
    void clear_wave();
    void update_wave(uint32_t, const IQ *);

  public:
    Rates step(uint32_t, const IQ *, int);
};
double quantile(std::vector<double> values, double q);
bool breathing_peak(const std::vector<double> &phase, double &hz, double &strength);
bool cardiac_peak(const std::vector<double> &phase, double breath, double &hz, double &strength);
} // namespace hrs
