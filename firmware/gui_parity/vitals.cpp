#include "model.hpp"
#include <numeric>

namespace hrs {
namespace {
bool similar(Signature a, Signature b, double tolerance) {
    return std::abs(a.distance - b.distance) <= range_step + 1e-8 && std::abs(a.hz - b.hz) <= tolerance;
}
Signature strongest(const std::vector<Peak> &peaks, double tolerance, Signature previous) {
    bool was_similar = false;
    size_t best_size = 0;
    double best_strength = -1;
    Signature best;
    for (const auto &spatial : peaks) {
        std::vector<const Peak *> local;
        for (const auto &p : peaks)
            if (p.distance >= spatial.distance && p.distance <= spatial.distance + range_step + 1e-8)
                local.push_back(&p);
        for (auto seed : local) {
            std::array<const Peak *, antennas> channels{};
            for (auto p : local) {
                auto &choice = channels[p->channel];
                if (p->hz >= seed->hz && p->hz <= seed->hz + tolerance &&
                    (!choice || p->strength > choice->strength))
                    choice = p;
            }
            std::vector<double> frequencies, distances, strengths;
            for (auto p : channels)
                if (p) {
                    frequencies.push_back(p->hz);
                    distances.push_back(p->distance);
                    strengths.push_back(p->strength);
                }
            if (frequencies.size() < 2)
                continue;
            Signature s{quantile(distances, .5), quantile(frequencies, .5)};
            bool stable = similar(previous, s, tolerance);
            double strength = quantile(strengths, .5);
            if (stable < was_similar || (stable == was_similar && (frequencies.size() < best_size ||
                                                                   (frequencies.size() == best_size &&
                                                                    strength <= best_strength))))
                continue;
            best = s;
            was_similar = stable;
            best_size = frequencies.size();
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

void Vitals::append(const IQ &iq, SignalFrame signal) {
    std::array<double, antennas> noise;
    for (int c = 0; c < antennas; ++c) {
        std::vector<double> amps;
        for (int b = 2; b < 128; ++b) {
            size_t ix = b * antennas + c;
            Complex value = iq[ix].value();
            if (signal.right) {
                Complex previous = previous_iq[ix].value();
                value = previous + (value - previous) * signal.fraction;
            }
            amps.push_back(std::abs(value));
        }
        noise[c] = quantile(amps, .5);
    }
    if (history.size() == window)
        history.pop_front();
    history.push_back(std::move(signal));
    if (recent_noise.size() == 50)
        recent_noise.pop_front();
    recent_noise.push_back(noise);
}

void Vitals::evaluate(uint32_t frame) {
    std::array<double, 33 * antennas> rank;
    rank.fill(-INFINITY);
    for (size_t ix = 0; ix < rank.size(); ++ix) {
        std::vector<double> snr, steps;
        double total = 0, max_tail = 0;
        int jumps = 0;
        for (int i = 0; i < window; ++i) {
            auto z = history[i].at(ix);
            if (i) {
                double d = std::abs(std::arg(z * std::conj(history[i - 1].at(ix))));
                steps.push_back(d);
                jumps += d >= 2.8;
                if (i >= window - 49)
                    max_tail = std::max(max_tail, d);
            }
            if (i >= window - 50) {
                double amp = std::abs(z);
                total += amp;
                snr.push_back(20 * std::log10((amp + 1e-9) /
                                              (recent_noise[i - (window - 50)][ix % antennas] + 1e-9)));
            }
        }
        double med = quantile(snr, .5);
        if (med <= 8 || max_tail >= 2.8 || jumps >= .01 * (window - 1))
            continue;
        double mean = total / 50, variance = 0;
        for (int i = window - 50; i < window; ++i) {
            double diff = std::abs(history[i].at(ix)) - mean;
            variance += diff * diff;
        }
        double cv = std::sqrt(variance / 50) / std::max(mean, 1e-9);
        if (cv < .7)
            rank[ix] = med - 10 * cv - 4 * quantile(steps, .95);
    }
    auto phase = [&](int ix) {
        std::vector<double> y(window);
        double prev = std::arg(history.front().at(ix)), correction = 0;
        const double pi = std::acos(-1.);
        for (int i = 0; i < window; ++i) {
            double next = std::arg(history[i].at(ix)), delta = next - prev;
            if (delta > pi)
                correction -= 2 * pi;
            if (delta < -pi)
                correction += 2 * pi;
            y[i] = next + correction;
            prev = next;
        }
        return y;
    };
    auto rank_order = [&](int a, int b) { return rank[a] != rank[b] ? rank[a] > rank[b] : a > b; };
    std::array<int, 33> rows;
    std::iota(rows.begin(), rows.end(), 0);
    auto row_score = [&](int r) {
        return *std::max_element(rank.begin() + r * antennas, rank.begin() + (r + 1) * antennas);
    };
    std::stable_sort(rows.begin(), rows.end(),
                     [&](int a, int b) { return row_score(a) > row_score(b); });
    std::vector<Peak> breathing, heart;
    int tried = 0;
    for (int row : rows) {
        std::array<int, antennas> paths;
        std::iota(paths.begin(), paths.end(), row * antennas);
        std::sort(paths.begin(), paths.end(), rank_order);
        for (int j = 0; j < 3 && tried < 12; ++j) {
            int ix = paths[j];
            if (!std::isfinite(rank[ix]))
                break;
            ++tried;
            double hz, strength;
            if (breathing_peak(phase(ix), hz, strength))
                breathing.push_back({(row + 5) * range_step, hz, strength, ix % antennas});
        }
        if (tried == 12)
            break;
    }
    Signature bg = strongest(breathing, .04, rr.preferred(frame)), hg;
    if (std::isfinite(bg.hz)) {
        std::vector<int> nearby;
        for (size_t ix = 0; ix < rank.size(); ++ix)
            if (std::isfinite(rank[ix]) &&
                std::abs((ix / antennas + 5) * range_step - bg.distance) <= 1.5 * range_step + 1e-8)
                nearby.push_back(ix);
        std::sort(nearby.begin(), nearby.end(), rank_order);
        for (auto ix : nearby) {
            double hz, strength;
            if (cardiac_peak(phase(ix), bg.hz, hz, strength))
                heart.push_back({(ix / antennas + 5) * range_step, hz, strength, ix % antennas});
        }
        hg = strongest(heart, .08, hr.preferred(frame));
        for (int n = 2; n <= 8; ++n)
            if (std::abs(hg.hz - n * bg.hz) < .05) {
                hg = {};
                break;
            }
    }
    rr.observe(frame, bg, true, .04);
    hr.observe(frame, hg, std::isfinite(rr.rate) && !rr.held, .08);
    instantaneous = {std::isfinite(rr.rate) ? hr.rate : NAN, rr.rate};
    hr_held = hr.held && std::isfinite(rr.rate);
    rr_held = rr.held;
}

void Vitals::clear_wave() {
    history.clear();
    recent_noise.clear();
    filled.clear();
    have_heat = evaluated = false;
    hr = Track{};
    rr = Track{};
    instantaneous = {};
    hr_held = rr_held = false;
}
void Vitals::update_wave(uint32_t f, const IQ *iq) {
    if (!iq) {
        clear_wave();
        return;
    }
    if (have_heat && f == last_heat)
        return;
    auto current = std::make_shared<Channels>();
    std::copy_n(iq->begin() + 5 * antennas, current->size(), current->begin());
    if (have_heat) {
        uint32_t jump = f - last_heat;
        while (!filled.empty() && f - filled.front() >= window)
            filled.pop_front();
        if (jump > 5)
            clear_wave();
        else if (jump > 1) {
            auto previous = history.back().left;
            for (uint32_t i = 1; i < jump; ++i) {
                append(*iq, {previous, current, double(i) / jump});
                filled.push_back(last_heat + i);
            }
        }
    }
    append(*iq, {current, nullptr, 0});
    previous_iq = *iq;
    last_heat = f;
    have_heat = true;
    if (filled.size() > 60) {
        evaluated = false;
        instantaneous = {};
        hr_held = rr_held = false;
    } else if (history.size() < window) {
        instantaneous = {};
        hr_held = rr_held = false;
    } else if (!evaluated || f - last_eval >= 20) {
        evaluated = true;
        last_eval = f;
        evaluate(f);
    } else if (rr_held && !rr.fresh(f)) {
        instantaneous = {};
        hr_held = rr_held = false;
    } else if (hr_held && !hr.fresh(f)) {
        instantaneous.heart = NAN;
        hr_held = false;
    }
}

Rates Vitals::step(uint32_t f, const IQ *iq, int presence) {
    bool interrupted = have_last && f - last > 10;
    last = f;
    have_last = true;
    if (presence != 1 || interrupted) {
        if (occupied) {
            clear_wave();
            minute.clear();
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
    update_wave(f, iq);
    uint32_t age = f - since;
    if (second != age / 10) {
        second = age / 10;
        minute.push_back(
            {f, {hr_held ? NAN : instantaneous.heart, rr_held ? NAN : instantaneous.breath}});
        while (!minute.empty() && f - minute.front().frame >= 600)
            minute.pop_front();
        if (age >= 600) {
            auto mean = [&](bool heart) {
                double sum = 0;
                int n = 0;
                bool recent = false;
                for (const auto &sample : minute) {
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
