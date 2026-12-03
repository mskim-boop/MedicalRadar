#include "model.hpp"

namespace hrs {
double quantile(std::vector<double> v, double q) {
    std::sort(v.begin(), v.end());
    double at = (v.size() - 1) * q;
    auto i = size_t(at);
    return v[i] + (at - i) * (v[std::min(i + 1, v.size() - 1)] - v[i]);
}

Spatial::Spatial(const Profile &profile)
    : p(profile), power(p.baseline.size()), excess(power.size()), neighbors(p.raised.size()) {
    for (size_t i = 0; i < p.raised.size(); ++i)
        for (size_t j = 0; j < p.raised.size(); ++j) {
            double d = 0;
            for (int k = 0; k < 3; ++k) {
                double dx = p.raised_xyz[i][k] - p.raised_xyz[j][k];
                d += dx * dx;
            }
            if (d <= .25 * .25)
                neighbors[i].push_back(j);
        }
}

void Spatial::classify(const IQ &iq) {
    for (int b = 0; b < bins; ++b)
        for (int c = 0; c < antennas; ++c) {
            auto z = iq[(b + first_bin) * antennas + c].value();
            sums[b * antennas + c] += z;
            energy[b] += std::norm(z);
        }
    if (++occ_count != 20)
        return;
    if (p.has_empty) {
        double maxpow = 0, maxmotion = -INFINITY, prevpow = 0, prevmotion = 0;
        for (int b = 0; b < bins; ++b) {
            double centered = energy[b];
            for (int c = 0; c < antennas; ++c)
                centered -= std::norm(sums[b * antennas + c]) / 20;
            double db = 10 * std::log10(1 + energy[b] / 240);
            double md = 10 * std::log10(1 + std::max(0., centered) / 240);
            motion[b] = md - p.motion_max[b];
            double pd = std::abs((db - p.center[b]) / p.scale[b]);
            double vd = (md - p.center[b + bins]) / p.scale[b + bins];
            if (b) {
                maxpow = std::max(maxpow, (prevpow + pd) * .5);
                maxmotion = std::max(maxmotion, (prevmotion + vd) * .5);
            }
            prevpow = pd;
            prevmotion = vd;
        }
        margin = maxpow - p.power_present;
        int vote = maxpow >= p.power_present
                       ? 1
                       : (maxpow <= p.power_empty && maxmotion <= p.motion_empty ? 0 : -1);
        votes.push_back(vote);
        if (votes.size() > 3)
            votes.pop_front();
        raw = votes.size() == 3 && votes[0] == votes[1] && votes[1] == vote ? vote : -1;
        have_motion = true;
    }
    occ_count = 0;
    sums.fill({});
    energy.fill(0);
}

void Spatial::accumulate_map(const IQ &iq) {
    if (!beam_count)
        std::fill(power.begin(), power.end(), 0);
    for (int b = 0; b < bins; ++b) {
        std::array<Beam, antennas> z;
        for (int c = 0; c < antennas; ++c)
            z[c] = Beam(iq[(b + first_bin) * antennas + c].value());
        for (int d = 0; d < p.directions; ++d) {
            Beam v{};
            for (int c = 0; c < antennas; ++c)
                v += z[c] * p.steering[d * antennas + c];
            float amplitude = std::abs(v);
            power[b * p.directions + d] += amplitude * amplitude;
        }
    }
    if (++beam_count != 5)
        return;
    beam_count = 0;
    has_map = true;
    for (size_t i = 0; i < power.size(); ++i) {
        power[i] /= 5;
        excess[i] = power[i] - 4 * std::max(p.baseline[i], p.baseline_median);
    }
    for (int b = 0; b < bins; ++b) {
        auto begin = excess.begin() + b * p.directions;
        float gate = std::max(1.f, .25f * *std::max_element(begin, begin + p.directions));
        for (auto it = begin; it != begin + p.directions; ++it)
            if (*it <= gate)
                *it = 0;
    }
    floor_power = 0;
    for (auto i : p.floor)
        floor_power += power[i];
}

bool Spatial::bed_motion() const {
    if (!have_motion)
        return false;
    for (auto i : p.raised)
        if (motion[i / p.directions] >= 6)
            return true;
    return false;
}

bool Spatial::compute_local(uint32_t frame) {
    if (frame - local_frame != 5)
        support.clear();
    local_frame = frame;
    float peak = 0;
    for (auto i : p.raised)
        peak = std::max(peak, excess[i]);
    std::vector<uint8_t> valid(p.raised.size()), near(valid.size());
    for (size_t i = 0; i < valid.size(); ++i) {
        auto cell = p.raised[i];
        float w = excess[cell];
        if (w <= 0 || w < .15 * peak || motion[cell / p.directions] < 12)
            continue;
        int count = 0;
        double measured = 0, empty = 0;
        for (int j : neighbors[i]) {
            auto ix = p.raised[j];
            count += excess[ix] > 0 && excess[ix] >= .35 * w;
            measured += power[ix];
            empty += p.baseline[ix];
        }
        valid[i] = count >= 4 && (1 + measured >= 4 * (1 + empty));
    }
    bool found = false;
    for (size_t i = 0; i < valid.size(); ++i) {
        if (valid[i] && support.size() == 2 && support[0][i] && support[1][i])
            found = true;
        for (auto j : neighbors[i])
            if (valid[j]) {
                near[i] = 1;
                break;
            }
    }
    if (support.size() == 2)
        support.pop_front();
    support.push_back(std::move(near));
    return found;
}

// Only the existence and anchor location of the echo enter the four output fields.
bool Spatial::select_echo(uint32_t frame, bool strong) {
    if (p.raised.empty())
        return false;
    auto weight = [&](int i) { return excess[p.raised[i]]; };
    auto cluster = [&](int i) {
        int count = 0;
        for (int j : neighbors[i])
            if (weight(j) >= .35 * weight(i))
                ++count;
        return count >= 8;
    };
    int peak = 0;
    for (size_t i = 1; i < p.raised.size(); ++i)
        if (weight(i) > weight(peak))
            peak = i;
    if (weight(peak) <= 0)
        return false;
    if (cluster(peak)) {
        anchor = peak;
        anchor_frame = frame;
        strong_anchor = strong;
        return true;
    }
    if (anchor < 0 || frame - anchor_frame > 30 || !(strong || strong_anchor))
        return false;
    auto candidates = neighbors[anchor];
    std::stable_sort(candidates.begin(), candidates.end(),
                     [&](int a, int b) { return weight(a) > weight(b); });
    for (auto i : candidates) {
        if (weight(i) < .5 * weight(peak))
            break;
        if (!cluster(i))
            continue;
        double measured = 1, empty = 1;
        for (int j : neighbors[i]) {
            measured += power[p.raised[j]];
            empty += p.baseline[p.raised[j]];
        }
        if (measured < 4 * empty)
            continue;
        if (occupied && strong && weight(i) >= .8 * weight(peak) && measured >= 10 * empty) {
            anchor = i;
            anchor_frame = frame;
            strong_anchor = true;
        }
        return true;
    }
    return false;
}

bool Spatial::standing(const std::vector<Point> &points) const {
    if (!p.ceiling || !have_motion)
        return false;
    for (const auto &q : points) {
        MaskKey key;
        for (int k = 0; k < 3; ++k)
            key[k] = int(std::floor(q[k] / .2f));
        if (p.masked.count(key))
            continue;
        Vec3 room = p.origin;
        for (int i = 0; i < 3; ++i)
            for (int j = 0; j < 3; ++j)
                room[i] += p.rotation[3 * i + j] * q[j];
        const auto &a = p.bounds;
        if (room[0] < a[0] - a[4] || room[0] > a[1] + a[4] || room[1] < a[2] || room[1] > a[3] ||
            room[2] < 1 || room[2] > 2)
            continue;
        double dist = std::sqrt(double(q[0]) * q[0] + double(q[1]) * q[1] + double(q[2]) * q[2]);
        if (dist > 3.5)
            continue;
        int bin = int(std::nearbyint(dist / range_step));
        for (int b = 0; b < bins; ++b)
            if (std::abs(b + first_bin - bin) <= 1 && motion[b] >= 6)
                return true;
    }
    return false;
}

SpatialResult Spatial::step(uint32_t frame, const IQ *iq, const std::vector<Point> &points) {
    bool gap = !iq || (have_frame && frame - last != 1);
    if (gap) {
        occ_count = beam_count = 0;
        sums.fill({});
        energy.fill(0);
        votes.clear();
        raw = -1;
        have_motion = has_map = false;
        margin = 0;
    }
    have_frame = true;
    last = frame;
    bool available = p.ready && iq;
    if (iq) {
        classify(*iq);
        accumulate_map(*iq);
    }
    bool updated = iq && !beam_count;
    bool enabled = available && raw != 0 && has_map && !p.bed.empty() && (!p.ceiling || bed_motion());
    if (!enabled || raw != 1) {
        anchor = -1;
        strong_anchor = false;
    }
    if (p.ceiling) {
        if (!enabled || !(raw == 1 || occupied || margin >= 0)) {
            support.clear();
            local_echo = false;
        } else if (updated)
            local_echo = compute_local(frame);
    }
    bool iq_present = raw == 1 || local_echo;
    if (!enabled || !iq_present)
        previous_echo = false;
    else if (updated)
        previous_echo = (raw == 1 && select_echo(frame, margin >= .5)) || local_echo;
    SpatialResult r;
    if (!available || gap) {
        occupied = started = has_height_since = false;
    }
    if (available) {
        if (!started) {
            started = true;
            start = frame;
        }
        if (previous_echo) {
            if (!has_height_since) {
                height_since = frame;
                has_height_since = true;
            }
            last_height = frame;
            occupied |= frame - height_since >= 30;
            r.presence = occupied ? 1 : -1;
        } else {
            has_height_since = false;
            if (occupied && frame - last_height <= 30)
                r.presence = 1;
            else {
                occupied = false;
                r.presence = frame - start < uint32_t(60 + (raw == 1 ? 5 : 0)) ? -1 : 0;
            }
        }
    }
    HrsPowerEvent e{};
    double db = updated && !p.floor.empty() ? 10 * std::log10(1 + floor_power) : NAN;
    r.fall = hrs_power_update(&alarm, frame, db, r.presence == 0 && !standing(points), 0, &e);
    return r;
}
} // namespace hrs
