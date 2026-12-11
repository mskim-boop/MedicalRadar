#include "model.hpp"
#include "hil_trace.hpp"
#include "fft_roots.hpp"
#include <numeric>
#include <cstdio>

namespace hrs {
namespace {
bool similar(Signature a, Signature b, double tolerance) {
    return std::abs(a.distance - b.distance) <= range_step + 1e-8 && std::abs(a.hz - b.hz) <= tolerance;
}
double median(double *a, unsigned n) {
    std::sort(a, a+n);
    return a[(n-1)/2] + .5*(a[n/2]-a[(n-1)/2]);
}
Signature strongest(const Peak *peaks, unsigned count, double tolerance, Signature previous) {
    bool was_similar = false;
    size_t best_size = 0;
    double best_strength = -1;
    Signature best;
    for (unsigned a = 0; a < count; ++a) {
        double low = peaks[a].distance, high = low + range_step + 1e-8;
        auto within = [&](const Peak &x) { return x.distance >= low && x.distance <= high; };
        for (unsigned b = 0; b < count; ++b) {
            const auto &seed = peaks[b];
            if (!within(seed)) continue;
            std::array<const Peak *, antennas> channels{};
            for (unsigned i = 0; i < count; ++i) {
                const auto &p = peaks[i];
                auto &choice = channels[p.channel];
                if (within(p) && p.hz >= seed.hz && p.hz <= seed.hz + tolerance &&
                    (!choice || p.strength > choice->strength))
                    choice = &p;
            }
            std::array<double, antennas> frequencies, distances, strengths;
            unsigned n = 0;
            for (auto p : channels)
                if (p) {
                    frequencies[n] = p->hz;
                    distances[n] = p->distance;
                    strengths[n++] = p->strength;
                }
            if (n < 2)
                continue;
            Signature s{median(distances.data(), n), median(frequencies.data(), n)};
            bool stable = similar(previous, s, tolerance);
            double strength = median(strengths.data(), n);
            if (stable < was_similar || (stable == was_similar && (n < best_size ||
                                                    (n == best_size && strength <= best_strength))))
                continue;
            best = s;
            was_similar = stable;
            best_size = n;
            best_strength = strength;
        }
    }
    return best;
}
} // namespace

// Rates are taken from the group's median frequency. A drawn waveform has no input into this output.
void Track::observe(uint32_t f, Signature current, bool accept, double tolerance) {
    if (!fresh(f)) {
        position = {};
        rate = NAN;
    }
    if (!std::isfinite(current.hz))
        pending = {};
    else {
        if (!similar(pending, current, tolerance))
            pending_since = f;
        pending = current;
        if (accept && (similar(position, current, tolerance) || f - pending_since >= 40)) {
            position = current;
            measured = f;
            rate = current.hz * 60;
            held = false;
            return;
        }
    }
    held = std::isfinite(rate);
}

namespace {
constexpr double pi = 3.14159265358979323846, phase_unit = 2*pi/256;
constexpr uint32_t zigzag(int d) { return d < 0 ? unsigned(-d*2-1) : unsigned(d*2); }
constexpr int unzigzag(uint32_t v) { return v & 1 ? -int((v+1)/2) : int(v/2); }
float amplitude_value(uint8_t value) {
    return amplitude256[value];
}
uint8_t amplitude_code(float value) {
    return value <= 0 ? 0 : uint8_t(std::min(255, std::max(1, 1 + int(std::lround(16 * std::log2(value))))));
}
} // namespace

void Vitals::put_bits(uint32_t &at, uint32_t value, unsigned n) {
    constexpr uint32_t capacity = raw_bytes * 8;
    while (n) {
        const unsigned shift = at % 32, k = std::min(32-shift, n);
        const uint32_t mask = (uint32_t(1) << k) - 1;
        auto &word = storage.word(at / 32);
        word = (word & ~(mask << shift)) | ((value & mask) << shift);
        value >>= k;
        at += k;
        if (at >= capacity) at = 0;
        n -= k;
    }
}

uint32_t Vitals::get_bits(uint32_t &at, unsigned n) const {
    constexpr uint32_t capacity = raw_bytes * 8;
    if (n == 0) return 0;
    unsigned shift = at & 31, index = at >> 5;
    uint32_t value = storage.word(index) >> shift;
    if (shift+n > 32)
        value |= storage.word(index+1 == raw_bytes/4 ? 0 : index+1) << (32-shift);
    at += n;
    if (at >= capacity) at -= capacity;
    return value & ((uint32_t(1)<<n)-1);
}

// Use past beam strengths to allocate *precision*, not to eliminate any of the
// GUI's 396 range/channel candidates. A contiguous band keeps all antennas in
// the neighboring ranges that the GUI can consider for the cardiac pass.
unsigned Vitals::choose_high(const VitalInput &input) const {
    std::array<float, 33> weight;
    std::array<float, antennas> noise_db{};
    if (history_rows >= block_rows)
        for (unsigned k = 0; k < block_rows; ++k) {
            const auto pos = (next_tail + tail - block_rows + k) % tail;
            for (int c = 0; c < antennas; ++c)
                noise_db[c] += 20.f*std::log10(recent_noise[pos][c]+1e-9f);
        }
    for (unsigned row = 0; row < weight.size(); ++row) {
        std::array<float, antennas> score;
        for (unsigned c = 0; c < antennas; ++c) {
            size_t ix = row*antennas+c;
            if (history_rows >= block_rows) {
                float sum = 0, sum2 = 0, snr = 0;
                for (unsigned k = 0; k < block_rows; ++k) {
                    const auto pos = (next_tail + tail - block_rows + k) % tail;
                    const unsigned code = amplitude[pos][ix];
                    float a = amplitude_value(code);
                    sum += a;
                    sum2 += a*a;
                    snr += code ? (code-1) * (.3010299956639812f*20.f/16.f) : -180.f;
                }
                float mean = sum / block_rows;
                float cv = mean <= 0 ? 1.f : std::sqrt(std::max(0.f, sum2 / block_rows - mean * mean)) / mean;
                score[c] = (snr-noise_db[c]) / block_rows - 10 * cv;
            } else {
                const auto z = input.signal[ix];
                float a = std::sqrt(float(z.re)*z.re + float(z.im)*z.im);
                score[c] = 20 * std::log10((a + 1e-9f) / (recent_noise[next_tail][c] + 1e-9f));
            }
        }
        std::sort(score.begin(), score.end());
        weight[row] = score[antennas-1] + score[antennas-2] + score[antennas-3];
    }
    unsigned best = 0;
    float favorite = -INFINITY;
    for (unsigned r = 0; r + high_rows <= weight.size(); ++r) {
        // Include both high-ranked range rows and the nearby lower-SNR paths.
        float w = std::accumulate(weight.begin() + r, weight.begin() + r + high_rows, 0.f);
        if (w > favorite) {
            favorite = w;
            best = r * antennas;
        }
    }
    return best;
}

bool Vitals::seal() {
    auto &b = storage.block(work_block);
    b.raw_start = raw_end;
    b.raw_bits = 0;
    for (unsigned ix = 0; ix < high_paths; ++ix) {
        b.raw_offset[ix] = uint16_t(b.raw_bits);
        for (unsigned c = 0; c < 2; ++c) {
            auto sample = [&](unsigned t) -> int {
                auto z = current_high[t][ix];
                return c == 0 ? z.re : z.im;
            };
            // Pick the shortest reversible encoding for this signed component.
            // 0..14: capped Rice delta, 15: raw, 16..31: packed offsets from min.
            std::array<unsigned, block_rows-1> d;
            int lo = sample(0), hi = lo, prev = lo;
            for (unsigned t = 1; t < block_rows; ++t) {
                const int v = sample(t);
                lo = std::min(lo, v);
                hi = std::max(hi, v);
                d[t-1] = zigzag(v - prev);
                prev = v;
            }
            const unsigned span = unsigned(hi - lo);
            const unsigned width = span ? 32 - unsigned(__builtin_clz(span)) : 0;
            unsigned cost = 16*block_rows, mode = 15;
            if (16 + width*block_rows < cost) {
                cost = 16 + width*block_rows;
                mode = 16 + width;
            }
            for (unsigned i = 0; i < 15 && 16 + (1+i)*(block_rows-1) < cost; ++i) {
                unsigned bits = 16;
                for (auto v : d) bits += std::min(v >> i, 15u) + 1 + ((v >> i) >= 15 ? 16u : i);
                if (bits < cost) {
                    cost = bits;
                    mode = i;
                }
            }
            if (raw_used + b.raw_bits + cost + 5 > raw_bytes * 8)
                return false;
            b.raw_bits += cost + 5;
            put_bits(raw_end, mode, 5);
            if (mode >= 16) {
                put_bits(raw_end, uint16_t(lo), 16);
                for (unsigned t = 0; t < block_rows; ++t)
                    put_bits(raw_end, unsigned(sample(t) - lo), mode - 16);
                continue;
            }
            const unsigned k = mode;
            put_bits(raw_end, uint16_t(sample(0)), 16);
            for (unsigned t = 1; t < block_rows; ++t) {
                if (k == 15 || (d[t-1] >> k) >= 15) {
                    if (k != 15) {
                        put_bits(raw_end, 0, 15);
                        put_bits(raw_end, 1, 1);
                    }
                    put_bits(raw_end, uint16_t(sample(t)), 16);
                } else {
                    const auto q = d[t-1] >> k;
                    put_bits(raw_end, uint32_t(1) << q, q + 1);
                    put_bits(raw_end, d[t-1], k);
                }
            }
        }
    }
    raw_used += b.raw_bits;
    peak_raw = std::max(peak_raw, raw_used);
    return true;
}

void Vitals::quantize_phase(HistoryStorage::Block &b) {
    for (auto &r : b.phase)
        r.fill(0);
    for (unsigned ix = 0; ix < low_paths; ++ix) {
        std::array<int, block_rows> v;
        int lo = 0, hi = 0;
        v[0] = current_low[0][ix];
        lo = hi = v[0];
        for (unsigned t = 1; t < block_rows; ++t) {
            int d = int(current_low[t][ix]) - int(current_low[t-1][ix]);
            if (d > 127) d -= 256;
            if (d < -128) d += 256;
            v[t] = v[t-1] + d;
            lo = std::min(lo, v[t]);
            hi = std::max(hi, v[t]);
        }
        // Four bins plus the anchor. No path is ever removed from ranking.
        unsigned width = std::max(1, (hi - lo + 2)/3);
        width = std::min(width, 255u);
        b.base[ix] = uint8_t(lo);
        b.width[ix] = uint8_t(width);
        for (unsigned t = 0; t < block_rows; ++t) {
            unsigned q = std::min(3u, unsigned(v[t] - lo + width/2)/width);
            b.phase[t][ix/4] |= uint8_t(q << ((ix%4)*2));
        }
    }
}

void Vitals::prepare(const IQ &iq, VitalInput &input) {
    std::copy_n(iq.begin()+5*antennas, input.signal.size(), input.signal.begin());
    for (int c = 0; c < antennas; ++c) {
        std::array<float, 126> amps;
        for (int b = 2; b < 128; ++b) {
            const auto sample = iq[b*antennas+c];
            const Beam z{float(sample.re),float(sample.im)};
            amps[b-2] = std::sqrt(std::norm(z));
        }
        auto mid = amps.begin() + amps.size()/2;
        std::nth_element(amps.begin(), mid, amps.end());
        input.noise[c] = (*mid + *std::max_element(amps.begin(), mid)) * .5f;
    }
}
void Vitals::append(const VitalInput &input) {
    if (work_row == block_rows) {
        // The preceding evaluation read all 400 rows, including the newest
        // high-band I/Q directly from current_high. The next evaluation is
        // exactly 20 contiguous inputs away. Its oldest 20 rows have expired
        // now, so reclaim that slot before preserving the preceding newest
        // block and overwriting current_high. At most 19 blocks use the ring.
        const unsigned next = (work_block + 1) % blocks;
        auto &expired = storage.block(next);
        raw_used -= expired.raw_bits;
        expired.raw_bits = 0;
        if (!seal()) {
            ++history_overruns;
            clear_wave();
            return;
        }
        work_block = next;
        work_row = 0;
    }
    history_rows = std::min(history_rows+1, unsigned(window));
    recent_noise[next_tail] = input.noise;
    auto &block = storage.block(work_block);
    if (!work_row)
        block.high_first = choose_high(input);
    const unsigned start = block.high_first;
    for (unsigned ix = 0; ix < paths; ++ix) {
        const auto s = input.signal[ix];
        const Beam z{float(s.re),float(s.im)};
        amplitude[next_tail][ix] = amplitude_code(std::sqrt(std::norm(z)));
        if (ix >= start && ix < start + high_paths) {
            current_high[work_row][ix-start] = s;
        } else {
            unsigned low = ix < start ? ix : ix - high_paths;
            current_low[work_row][low] = uint8_t(std::lround(std::atan2(z.imag(), z.real()) * float(1./phase_unit)));
        }
    }
    next_tail = (next_tail + 1) % tail;
    if (++work_row == block_rows)
        quantize_phase(block);
}

void Vitals::read_path(unsigned path, float *phase, double *amp, bool tail_only) const {
    std::array<IQSample, window> samples;
    std::array<bool, window> exact;
    unsigned i = 0, block = (work_block + 1) % blocks;
    for (unsigned j = 0; j < blocks; ++j) {
        const auto &b = storage.block(block);
        if (tail_only && i + block_rows <= window-tail) {
            i += block_rows;
            block = (block+1) % blocks;
            continue;
        }
        bool high = path >= b.high_first && path < b.high_first + high_paths;
        unsigned start = i;
        if (high && block != work_block) {
            unsigned local = path - b.high_first;
            uint32_t at = (b.raw_start + b.raw_offset[local]) % (raw_bytes * 8);
            for (unsigned c = 0; c < 2; ++c) {
                const unsigned k = get_bits(at, 5);
                int16_t value = int16_t(get_bits(at, 16));
                for (unsigned t = 0; t < block_rows; ++t) {
                    int sample = value;
                    if (k >= 16) {
                        sample += int(get_bits(at, k - 16));
                    } else if (t) {
                        unsigned zeros = 0;
                        if (k != 15) {
                            auto look = at;
                            zeros = unsigned(__builtin_ctz(get_bits(look, 16)));
                            at += zeros+1;
                            if (at >= raw_bytes*8) at -= raw_bytes*8;
                        }
                        if (k == 15 || zeros == 15)
                            value = int16_t(get_bits(at, 16));
                        else
                            value = int16_t(int(value) + unzigzag((zeros << k) | get_bits(at, k)));
                        sample = value;
                    }
                    auto &z = samples[start + t];
                    if (c == 0) z.re = int16_t(sample);
                    else z.im = int16_t(sample);
                }
            }
        }
        for (unsigned t = 0; t < block_rows; ++t, ++i) {
            exact[i] = high;
            if (high) {
                if (block == work_block)
                    samples[i] = current_high[t][path - b.high_first];
            } else if (!tail_only) {
                unsigned low = path < b.high_first ? path : path - high_paths;
                unsigned q = uint8_t(b.base[low] + b.width[low] * ((b.phase[t][low/4] >> ((low%4)*2)) & 3));
                phase[i] = (q < 128 ? float(q) : float(q) - 256.f) * float(phase_unit);
            }
        }
        block = (block + 1) % blocks;
    }
    for (unsigned t = tail_only ? window-tail : 0; t < window; ++t) {
        if (exact[t]) {
            auto sample = samples[t];
            Beam z{float(sample.re),float(sample.im)};
            if (!tail_only)
                phase[t] = z == Beam{} ? -0.f : std::atan2(z.imag(), z.real());
            if (t >= window-tail)
                amp[t-(window-tail)] = std::sqrt(double(sample.re)*sample.re+double(sample.im)*sample.im);
        } else if (t >= window-tail) {
            amp[t-(window-tail)] = amplitude_value(amplitude[(next_tail + t-(window-tail)) % tail][path]);
        }
    }
}

void Vitals::evaluate(uint32_t frame) {
    HRS_TIME_START(rank);
    rank.fill(-INFINITY);
    rank_final.fill(false);
    for (size_t ix = 0; ix < rank.size(); ++ix) {
        // The 8-bit amplitude scale rounds to 1/16 octave. A 1.03 factor
        // bounds the original (including exact-coded) amplitude from above.
        // If 26 of 50 upper bounds are below 8 dB, the median cannot pass.
        unsigned below = 0;
        for (unsigned r = 0, pos = next_tail; r < tail && below < 26; ++r, pos = (pos+1)%tail)
            below += 1.03f*amplitude_value(amplitude[pos][ix]) + 1e-9f <=
                     2.5118864f*(recent_noise[pos][ix%antennas] + 1e-9f);
        if (below >= 26)
            continue;
        std::array<double, tail> amps, snr;
        read_path(ix, nullptr, amps.data(), true);
        double total = 0;
        for (unsigned i = 0, pos = next_tail; i < tail; ++i, pos = (pos + 1) % tail) {
            total += amps[i];
            snr[i] = (amps[i] + 1e-9) / (recent_noise[pos][ix % antennas] + 1e-9);
        }
        auto mid = snr.begin() + tail/2;
        std::nth_element(snr.begin(), mid, snr.end());
        double med = 10 * std::log10(*mid * *std::max_element(snr.begin(), mid));
        if (med <= 8)
            continue;
        double mean = total / tail, variance = 0;
        for (double amp : amps) {
            double diff = amp - mean;
            variance += diff * diff;
        }
        double cv = std::sqrt(variance / tail) / std::max(mean, 1e-9);
        if (cv < .7)
            rank[ix] = med-10*cv; // optimistic rank, before the nonnegative phase penalty
    }
    HRS_TIME_STOP(rank);
    auto refine_rank = [&](int ix) {
        if (rank_final[ix] || !std::isfinite(rank[ix])) return;
        rank_final[ix] = true;
        std::array<double, tail> amps;
        read_path(ix, candidate_phase.data(), amps.data());
        std::array<float, window - 1> steps;
        int jumps = 0;
        for (unsigned i = 1; i < window; ++i) {
            float a = float(candidate_phase[i]), b = float(candidate_phase[i-1]);
            float d = (a == 0 && std::signbit(a)) || (b == 0 && std::signbit(b)) ? 0 : std::abs(a-b);
            if (d > float(pi)) d = float(2*pi) - d;
            steps[i-1] = d;
            if (d >= 2.8 && (++jumps >= 4 || i >= window - 49)) {
                jumps = 4;
                break;
            }
        }
        if (jumps >= 4) {
            rank[ix] = -INFINITY;
            return;
        }
        constexpr double at = (window - 2) * .95;
        constexpr unsigned i = unsigned(at);
        auto q = steps.begin() + i;
        std::nth_element(steps.begin(), q, steps.end());
        double p95 = *q + (at - i) * (*std::min_element(q+1, steps.end()) - *q);
        rank[ix] -= 4*std::max(0., p95);
    };
    auto phase = [&](int ix, Samples &target) {
        std::array<double, tail> amps;
        read_path(ix, target.data(), amps.data());
        float prev = target[0], correction = 0;
        for (auto &v : target) {
            float next = v, delta = next - prev;
            if (delta > float(pi)) correction -= float(2*pi);
            if (delta < -float(pi)) correction += float(2*pi);
            v = next + correction;
            prev = next;
        }
    };
    auto rank_order = [&](int a, int b) { return rank[a] != rank[b] ? rank[a] > rank[b] : a > b; };
    auto spectra = [&](const int *indices, int count, bool heart, double breath, Peak *out) {
        for (int i = 0; i < count; ++i) {
            auto &result = spectral_results[i];
            if (auto *other = assistant ? assistant->acquire() : nullptr) {
                phase(indices[i], *other);
                assistant->start(heart, breath, result);
            } else {
                phase(indices[i], candidate_phase);
                result.found = heart ? cardiac_peak(spectrum, candidate_phase, breath, result.hz, result.strength)
                                     : breathing_peak(spectrum, candidate_phase, result.hz, result.strength);
            }
        }
        if (assistant) assistant->finish();
        // Consume in the original selection order, including tie behavior.
        unsigned found = 0;
        for (int i = 0; i < count; ++i) {
            const auto &result = spectral_results[i];
            int ix = indices[i];
            if (result.found)
                out[found++] = {(ix / antennas + 5) * range_step, result.hz, result.strength, ix % antennas};
        }
        return found;
    };
    std::array<Peak, 12> breathing;
    std::array<Peak, 4 * antennas> heart;
    std::array<int, 12> breath_paths;
    int tried = 0;
    std::array<bool, 33> picked{};
    HRS_TIME_START(breath);
    while (tried < 12) {
        // First find an actual row maximum or refine its best upper bound.
        // Since rank can only go down, the first final maximum is the
        // original globally strongest row (ties still favor lower rows).
        int best = -1;
        for (int i = 0; i < int(paths); ++i)
            if (!picked[i/antennas] && std::isfinite(rank[i]) &&
                (best < 0 || rank[i] > rank[best]))
                best = i;
        if (best < 0) break;
        if (!rank_final[best]) {
            refine_rank(best);
            continue;
        }
        const int row = best/antennas;
        picked[row] = true;
        std::array<int, antennas> paths;
        std::iota(paths.begin(), paths.end(), row * antennas);
        for (int ix : paths)
            refine_rank(ix);
        std::sort(paths.begin(), paths.end(), rank_order);
        for (int j = 0; j < 3 && tried < 12; ++j) {
            int ix = paths[j];
            if (!std::isfinite(rank[ix])) break;
            breath_paths[tried++] = ix;
        }
    }
    unsigned nb = spectra(breath_paths.data(), tried, false, NAN, breathing.data());
    Signature bg = strongest(breathing.data(), nb, .04, rr.preferred(frame)), hg;
    HRS_TIME_STOP(breath);
    HRS_TIME_START(heart);
    if (std::isfinite(bg.hz)) {
        // The +/- 1.5-bin interval includes at most four integer range bins.
        std::array<int, 4 * antennas> nearby;
        unsigned count = 0;
        for (size_t ix = 0; ix < rank.size(); ++ix) {
            if (!std::isfinite(rank[ix]) ||
                std::abs((ix / antennas + 5) * range_step - bg.distance) > 1.5 * range_step + 1e-8)
                continue;
            refine_rank(int(ix));
            if (std::isfinite(rank[ix]))
                nearby[count++] = int(ix);
        }
        std::sort(nearby.begin(), nearby.begin()+count, rank_order);
        auto nh = spectra(nearby.data(), count, true, bg.hz, heart.data());
        hg = strongest(heart.data(), nh, .08, hr.preferred(frame));
        for (int n = 2; n <= 8; ++n)
            if (std::abs(hg.hz - n * bg.hz) < .05) {
                hg = {};
                break;
            }
    }
    HRS_TIME_STOP(heart);
    rr.observe(frame, bg, true, .04);
    hr.observe(frame, hg, std::isfinite(rr.rate) && !rr.held, .08);
    instantaneous = {std::isfinite(rr.rate) ? hr.rate : NAN, rr.rate};
    hr_held = hr.held && std::isfinite(rr.rate);
    rr_held = rr.held;
}

void Vitals::clear_wave() {
    next_tail = history_rows = work_block = work_row = 0;
    raw_end = raw_used = 0;
    for (unsigned i = 0; i < blocks; ++i)
        storage.block(i).raw_bits = 0;
    have_heat = false;
    hr = Track{};
    rr = Track{};
    instantaneous = {};
    hr_held = rr_held = false;
}
void Vitals::update_wave(uint32_t f, const VitalInput *input) {
    if (!input) {
        clear_wave();
        return;
    }
    if (have_heat && f == last_heat)
        return;

    HRS_TIME_START(append);
    // A few lost Wi-Fi frames (a second or two) are padded with the current input so the
    // 40-second wave and the one-minute averages continue; longer gaps start over.
    if (have_heat && f - last_heat != 1) {
        if (f - last_heat <= bridged_gap)
            for (uint32_t k = 1; k < f - last_heat; ++k)
                append(*input);
        else
            clear_wave();
    }
    append(*input);
    last_heat = f;
    have_heat = true;
    HRS_TIME_STOP(append);
    if (history_rows < window) {
        instantaneous = {};
        hr_held = rr_held = false;
    } else if (work_row == block_rows) {
        evaluate(f);
    } else if (rr_held && !rr.fresh(f)) {
        instantaneous = {};
        hr_held = rr_held = false;
    } else if (hr_held && !hr.fresh(f)) {
        instantaneous.heart = NAN;
        hr_held = false;
    }
}

Rates Vitals::step(uint32_t f, const VitalInput *input, int presence) {
    if (soft_broken) {
        soft_broken = false;
        if (!have_last || f - last - 1 >= max_kept_gap)
            break_stream();
    }
    // Up to bridged_gap lost frames keep the one-minute averages; the wave is padded below.
    bool interrupted = have_last && f - last > bridged_gap;
    last = f;
    have_last = true;
    if (presence != 1 || interrupted) {
        if (occupied) {
            clear_wave();
            minute_count = minute_next = 0;
            displayed = {};
            second = UINT32_MAX;
        }
        occupied = false;
    }
    if (presence != 1)
        return {};
    if (!occupied) {
        since = f;
        occupied = true;
    }
    update_wave(f, input);
    uint32_t age = f - since;
    if (second != age / 10) {
        second = age / 10;
        while (minute_count && f - minute[(minute_next + 61 - minute_count) % 61].frame >= 600)
            --minute_count;
        // A new observation can be only one frame after the preceding bucket.
        // A 600-frame window can intersect 61 distinct one-second buckets.
        minute[minute_next] = {f, {hr_held ? NAN : instantaneous.heart, rr_held ? NAN : instantaneous.breath}};
        minute_next = (minute_next + 1) % 61;
        minute_count = std::min(61u, minute_count + 1);
        if (age >= 600) {
            auto mean = [&](bool heart) {
                double sum = 0;
                int n = 0;
                bool recent = false;
                for (unsigned i = 0; i < minute_count; ++i) {
                    const auto &sample = minute[(minute_next + 61 - minute_count+i)%61];
                    double value = heart ? sample.rate.heart : sample.rate.breath;
                    if (std::isfinite(value) && value > 0) {
                        sum += value;
                        ++n;
                        recent |= f - sample.frame <= 20;
                    }
                }
                return recent ? sum / n : double(NAN);
            };
            displayed = {mean(true), mean(false)};
        }
    }
    return displayed;
}
} // namespace hrs
