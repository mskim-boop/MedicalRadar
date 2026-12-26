#include "model.hpp"
#include "beam_lags.hpp"
#include <new>
#include <algorithm>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>

namespace hrs {
Spatial::Spatial(const Profile &profile)
    : p(profile), raised(
#ifdef HRS_HIL
            // Replay can alternate two ceiling sites without reallocating an
            // initialized Processor or fragmenting the USB driver's heap.
            new(std::nothrow) RaisedScratch[Profile::ceiling_raised_limit]{}
#else
            p.raised.size ? new(std::nothrow) RaisedScratch[p.raised.size]{} : nullptr
#endif
            ) {}

void Spatial::classify(const IQ &iq) {
    for (int b = 0; b < bins; ++b)
        for (int c = 0; c < antennas; ++c) {
            auto z = iq[(b + first_bin) * antennas + c];
            auto &sum = sums[b * antennas + c];
            sum[0] += z.re;
            sum[1] += z.im;
            energy[b] += double(int64_t(z.re)*z.re + int64_t(z.im)*z.im);
        }
    if (++occ_count != 20)
        return;
    if (p.has_empty) {
        double maxpow = 0, maxmotion = -INFINITY, prevpow = 0, prevmotion = 0;
        for (int b = 0; b < bins; ++b) {
            double centered = energy[b];
            for (int c = 0; c < antennas; ++c) {
                const auto &z = sums[b * antennas + c];
                centered -= double(int64_t(z[0])*z[0] + int64_t(z[1])*z[1]) / 20;
            }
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
        votes[0] = votes[1];
        votes[1] = votes[2];
        votes[2] = int8_t(vote);
        vote_count = std::min(3u, vote_count+1);
        raw = vote_count == 3 && votes[0] == votes[1] && votes[1] == vote ? vote : -1;
        have_motion = true;
    }
    occ_count = 0;
    sums.fill({});
    energy.fill(0);
}

void Spatial::accumulate_map(const IQ &iq) {
    if (!p.ready) {
        return;
    }
    constexpr int dir = Profile::directions;
    if (beam_count < 4) {
        std::copy_n(iq.begin() + first_bin * antennas, bins * antennas,
                    beam_history[beam_count++].begin());
        return;
    }
    beam_count = 0;
    has_map = true;
    unsigned floor = 0, raised_end = 0;
    std::array<unsigned, bins> active;
    unsigned active_count = 0;
    for (unsigned b = 0; b < bins; ++b) {
        auto &cov = covariance[b];
        const unsigned end = (b+1)*dir;
        cov.floor_at = floor;
        cov.raised_at = raised_end;
        while (floor < p.floor.size && p.floor[floor] < end) ++floor;
        while (raised_end < p.raised.size && p.raised[raised_end] < end) ++raised_end;
        cov.floor_end = floor;
        cov.raised_end = raised_end;
        cov.full = cov.raised_at != cov.raised_end;
        if (cov.floor_at == cov.floor_end && !cov.full)
            continue;
        active[active_count++] = b;
        cov.corr.fill(0);
        cov.floor_sum = 0;
        cov.peak = cov.dc = 0;
        for (int f = 0; f < 5; ++f) {
            Beam z[antennas];
            for (int c = 0; c < antennas; ++c) {
                auto x = f == 4 ? iq[(b+first_bin)*antennas+c] : beam_history[f][b*antennas+c];
                z[c] = {float(x.re), float(x.im)};
                cov.dc += std::norm(z[c]);
            }
            for (auto pair : beam_pairs) {
                auto x = z[pair.a], y = z[pair.b];
                cov.corr[2*pair.lag] += x.real()*y.real() + x.imag()*y.imag();
                cov.corr[2*pair.lag+1] += pair.sign*(x.imag()*y.real() - x.real()*y.imag());
            }
        }
        cov.dc *= 1.f/(5*antennas*antennas);
    }
    float raw_sq = 0, background_sq = 0, dot = 0, excess = 0;
    unsigned hot = 0;
    for (int d = 0; d < dir; ++d) {
        // Reuse one flash-cache line group for all distance rows. A
        // range-major walk repeatedly loaded the 80 KiB kernel on ESP32.
        std::array<float, 40> weights;
        std::memcpy(weights.data(), beam_weights[d], sizeof(weights));
        for (unsigned i = 0; i < active_count; ++i) {
            const unsigned b = active[i], cell = b*dir+d;
            auto &cov = covariance[b];
            bool floor_cell = cov.floor_at < cov.floor_end && p.floor[cov.floor_at] == cell;
            if (!cov.full && !floor_cell)
                continue;
            float v0 = cov.dc, v1 = 0, v2 = 0, v3 = 0;
            for (unsigned j = 0; j < cov.corr.size(); j += 4) {
                v0 += cov.corr[j]*weights[j];
                v1 += cov.corr[j+1]*weights[j+1];
                v2 += cov.corr[j+2]*weights[j+2];
                v3 += cov.corr[j+3]*weights[j+3];
            }
            const float raw_power = std::max(0.f, (v0+v1)+(v2+v3));
            if (floor_cell) {
                cov.floor_sum += raw_power;
                const float baseline = p.baseline[cell];
                raw_sq += raw_power * raw_power;
                background_sq += baseline * baseline;
                dot += raw_power * baseline;
                const float above = raw_power - 4.f * std::max(baseline, p.baseline_median);
                if (above > 0) { excess += above; ++hot; }
                ++cov.floor_at;
            }
            if (cov.full) {
                const float delta = raw_power-4*std::max(p.baseline[cell], p.baseline_median);
                cov.peak = std::max(cov.peak, delta);
                if (cov.raised_at < cov.raised_end && p.raised[cov.raised_at] == cell) {
                    auto &point = raised[cov.raised_at++];
                    point.power = raw_power;
                    point.excess = delta;
                }
            }
        }
    }
    floor_power = 0;
    for (unsigned i = 0; i < active_count; ++i)
        floor_power += covariance[active[i]].floor_sum;
    floor_shape_bp = floor_excess_bp = floor_hot_cells = -1;
    if (raw_sq > 0 && background_sq > 0 && floor_power > 0 && std::isfinite(dot) &&
            std::isfinite(raw_sq) && std::isfinite(background_sq) && std::isfinite(excess)) {
        const auto bp = [](float ratio) { return int16_t(std::round(10000.f * std::clamp(ratio, 0.f, 1.f))); };
        floor_shape_bp = bp(1.f - dot / (std::sqrt(raw_sq) * std::sqrt(background_sq)));
        floor_excess_bp = bp(excess / float(floor_power));
        floor_hot_cells = int16_t(hot);
    }
    for (unsigned i = 0; i < p.raised.size; ++i)
        if (raised[i].excess <= std::max(1.f, .25f*covariance[p.raised[i]/dir].peak))
            raised[i].excess = 0;
}

bool Spatial::bed_motion() const {
    if (!have_motion)
        return false;
    for (size_t i = 0; i < p.raised.size; ++i)
        if (motion[p.raised[i] / Profile::directions] >= 6)
            return true;
    return false;
}
bool Spatial::bed_reflects() const {
    for (size_t i = 0; i < p.raised.size; ++i)
        if (raised[i].excess > 0)
            return true;
    return false;
}
// Motion in range bins that hold floor cells but no bed cell: someone at floor level beside
// the bed (a fall, getting up) rather than a sleeper.
bool Spatial::floor_moves() const {
    if (!have_motion)
        return false;
    std::array<bool, bins> bed{}, floor{};
    for (size_t i = 0; i < p.raised.size; ++i)
        bed[p.raised[i] / Profile::directions] = true;
    for (size_t i = 0; i < p.floor.size; ++i)
        if (p.floor[i] / Profile::directions < bins)
            floor[p.floor[i] / Profile::directions] = true;
    for (int b = 0; b < bins; ++b)
        if (floor[b] && !bed[b] && motion[b] >= 3)
            return true;
    return false;
}
bool Spatial::compute_local(uint32_t frame) {
    if (frame - local_frame != 5)
        support_count = 0;
    local_frame = frame;
    float peak = 0;
    for (size_t i = 0; i < p.raised.size; ++i)
        peak = std::max(peak, raised[i].excess);
    for (size_t i = 0; i < p.raised.size; ++i) {
        auto cell = p.raised[i];
        float w = raised[i].excess;
        raised[i].valid = 0;
        if (w <= 0 || w < .15 * peak || motion[cell / Profile::directions] < 12)
            continue;
        int count = 0;
        double measured = 0, empty = 0;
        for (size_t off = p.offsets[i]; off < p.offsets[i+1]; ++off) {
            auto j = p.neighbors[off];
            count += raised[j].excess > 0 && raised[j].excess >= .35 * w;
            measured += raised[j].power;
            empty += p.baseline[p.raised[j]];
        }
        raised[i].valid = count >= 4 && (1 + measured >= 4 * (1 + empty));
    }
    bool found = false;
    for (size_t i = 0; i < p.raised.size; ++i) {
        if (raised[i].valid && support_count == 2 && raised[i].support[0] && raised[i].support[1])
            found = true;
        auto &near = raised[i].support[support_slot];
        near = 0;
        for (size_t off = p.offsets[i]; off < p.offsets[i+1]; ++off)
            if (raised[p.neighbors[off]].valid) {
                near = 1;
                break;
            }
    }
    support_slot ^= 1;
    support_count = std::min(2u, support_count + 1);
    return found;
}

// A person lying still on the bed reflects mostly from one cell: it is far above the empty room,
// but only 6-7 of its neighbors reach 35% of it, so the GUI's 8-neighbor cluster test fails and
// presence fell to empty every few seconds (HRS-2026-0003, 2026-12-11 lying test: 14 changes and
// 2 false floor falls in 10 minutes). Accept such a peak when at least 6 neighbors reach 35% and
// its neighborhood is 4x the empty-room baseline, the same power test the anchor fallback uses.
bool Spatial::sharp_echo(int peak) const {
    int count = 0;
    double measured = 1, empty = 1;
    for (size_t off = p.offsets[peak]; off < p.offsets[peak+1]; ++off) {
        auto i = p.neighbors[off];
        count += raised[i].excess >= .35 * raised[peak].excess;
        measured += raised[i].power;
        empty += p.baseline[p.raised[i]];
    }
    return count >= 6 && measured >= 4 * empty;
}

// Only the existence and anchor location of the echo enter the four output fields.
bool Spatial::select_echo(uint32_t frame, bool strong) {
    if (!p.raised.size)
        return false;
    auto cluster = [&](int i) {
        int count = 0;
        for (size_t off = p.offsets[i]; off < p.offsets[i+1]; ++off)
            if (raised[p.neighbors[off]].excess >= .35 * raised[i].excess)
                ++count;
        return count >= 8;
    };
    int peak = 0;
    for (size_t i = 1; i < p.raised.size; ++i)
        if (raised[i].excess > raised[peak].excess) peak = int(i);
    if (raised[peak].excess <= 0)
        return false;
    if (cluster(peak)) {
        anchor = peak;
        anchor_frame = frame;
        strong_anchor = strong;
        return true;
    }
    if (strong && sharp_echo(peak)) {
        anchor = peak;
        anchor_frame = frame;
        strong_anchor = true;
        return true;
    }
    if (anchor < 0 || frame - anchor_frame > 30 || !(strong || strong_anchor))
        return false;
    int best = -1;
    double best_ratio = 0;
    // Neighbors are sorted by cell index. Select the same first passing cell
    // as the stable weight sort, without a per-frame heap allocation.
    for (size_t off = p.offsets[anchor]; off < p.offsets[anchor+1]; ++off) {
        auto i = p.neighbors[off];
        if (raised[i].excess < .5 * raised[peak].excess || (best >= 0 && raised[i].excess <= raised[best].excess) || !cluster(i))
            continue;
        double measured = 1, empty = 1;
        for (size_t j = p.offsets[i]; j < p.offsets[i+1]; ++j) {
            auto ix = p.neighbors[j];
            measured += raised[ix].power;
            empty += p.baseline[p.raised[ix]];
        }
        if (measured >= 4 * empty) {
            best = i;
            best_ratio = measured / empty;
        }
    }
    if (best < 0)
        return false;
    if (occupied && strong && raised[best].excess >= .8 * raised[peak].excess && best_ratio >= 10) {
        anchor = best;
        anchor_frame = frame;
        strong_anchor = true;
    }
    return true;
}

bool Spatial::standing(const uint8_t *points, size_t count) const {
    if (!p.ceiling || !have_motion)
        return false;
    for (size_t i = 0; i < count; ++i) {
        Point q;
        std::memcpy(q.data(), points + i * sizeof(q), sizeof(q));
        double dist = std::sqrt(double(q[0]) * q[0] + double(q[1]) * q[1] + double(q[2]) * q[2]);
        if (dist > 3.5)
            continue;
        MaskKey key;
        for (int k = 0; k < 3; ++k)
            key[k] = int(std::floor(q[k] / .2f));
        bool masked = false;
        for (size_t j = 0; j < p.masked.size; ++j)
            if (p.masked[j] == key) {
                masked = true;
                break;
            }
        if (masked)
            continue;
        Vec3 room = p.origin;
        for (int i = 0; i < 3; ++i)
            for (int j = 0; j < 3; ++j)
                room[i] += p.rotation[3 * i + j] * q[j];
        const auto &a = p.bounds;
        if (room[0] < a[0] - a[4] || room[0] > a[1] + a[4] || room[1] < a[2] || room[1] > a[3] ||
            room[2] < 1 || room[2] > 2)
            continue;
        int bin = int(std::nearbyint(dist / range_step));
        for (int b = 0; b < bins; ++b)
            if (std::abs(b + first_bin - bin) <= 1 && motion[b] >= 6)
                return true;
    }
    return false;
}

// A point 0.3-1 m above the floor over the bed (within 3.5 m, not a learned static cell):
// someone lying or sitting on the bed. A flat sleeper shows at 0.3-0.4 m (JCC-2026-0003,
// 2026-12-18 10:14-10:21: six false floor falls while the bed beam had lost them); someone on
// the floor stays below 0.3 m. A person who fell is beside the bed, near the floor.
// Points beside the bed are not used: furniture reflects there at every height, and a person
// sitting on the floor after a fall looks like one sitting on a chair.
bool Spatial::bed_point(const uint8_t *points, size_t count) const {
    if (!p.ceiling)
        return false;
    const auto &a = p.bounds;
    for (size_t i = 0; i < count; ++i) {
        Point q;
        std::memcpy(q.data(), points + i * sizeof(q), sizeof(q));
        double dist = std::sqrt(double(q[0]) * q[0] + double(q[1]) * q[1] + double(q[2]) * q[2]);
        if (dist > 3.5)
            continue;
        MaskKey key;
        for (int k = 0; k < 3; ++k)
            key[k] = int(std::floor(q[k] / .2f));
        bool masked = false;
        for (size_t j = 0; j < p.masked.size; ++j)
            if (p.masked[j] == key) {
                masked = true;
                break;
            }
        if (masked)
            continue;
        Vec3 room = p.origin;
        for (int r = 0; r < 3; ++r)
            for (int c = 0; c < 3; ++c)
                room[r] += p.rotation[3 * r + c] * q[c];
        if (room[0] >= a[0] && room[0] <= a[1] && room[1] >= a[2] && room[1] <= a[3] &&
            room[2] >= .3 && room[2] <= 1)
            return true;
    }
    return false;
}

bool Spatial::floor_level_point(const uint8_t *points, size_t count) const {
    const auto &a = p.bounds;
    for (size_t i = 0; points && i < count; ++i) {
        Point q;
        std::memcpy(q.data(), points + i * sizeof(q), sizeof(q));
        const double sq = double(q[0])*q[0] + double(q[1])*q[1] + double(q[2])*q[2];
        if (!(sq <= 3.5*3.5)) continue;
        Vec3 room = p.origin;
        for (int j = 0; j < 3; ++j)
            for (int k = 0; k < 3; ++k) room[j] += p.rotation[3*j+k] * q[k];
        const bool over_bed = room[0] >= a[0] && room[0] <= a[1] && room[1] >= a[2] && room[1] <= a[3];
        if (!over_bed && room[2] >= -.25 && room[2] <= .50) return true;
    }
    return false;
}

void Spatial::floor_points(const uint8_t *points, size_t count, FloorReading &reading) const {
    const auto &bounds = p.bounds;
    for (size_t i = 0; i < count; ++i) {
        Point q;
        std::memcpy(q.data(), points + i * sizeof(q), sizeof(q));
        const double sq = double(q[0])*q[0] + double(q[1])*q[1] + double(q[2])*q[2];
        if (!(sq <= 3.5*3.5)) continue;
        Vec3 room = p.origin;
        for (int j = 0; j < 3; ++j)
            for (int k = 0; k < 3; ++k) room[j] += p.rotation[3*j+k] * q[k];
        if (room[0] < bounds[0]-bounds[4] || room[0] > bounds[1]+bounds[4] ||
            room[1] < bounds[2] || room[1] > bounds[3]) continue;
        if (room[2] < -.25) ++reading.below_points;
        else if (room[2] <= .50 && (room[0] < bounds[0] || room[0] > bounds[1])) ++reading.low_points;
    }
}

void Spatial::break_stream() {
    step(last + 1, nullptr, nullptr, 0);
    have_frame = false;
    hrs_power_reset(&alarm);
}

FloorReading FloorTrace::add(double raw_db) {
    if (!std::isfinite(raw_db) || raw_db < 0) {
        reset();
        return {};
    }
    const auto cdb = [](double db) { return int16_t(std::min(std::round(100 * db), 32767.)); };
    db[next] = raw_db;
    next = (next + 1) % 11;
    if (count < 11) ++count;
    FloorReading reading{cdb(raw_db), -1};
    if (count == 11) {
        double sorted[11];
        for (unsigned i = 0; i < 11; ++i) {
            unsigned at = i;
            while (at && sorted[at-1] > db[i]) {
                sorted[at] = sorted[at-1];
                --at;
            }
            sorted[at] = db[i];
        }
        const double spread = sorted[9] - sorted[1]; // P90 - P10 for 11 values.
        reading.spread_cdb = cdb(spread);
        reading.quiet_5s = spread < quiet_limit_db;
    }
    return reading;
}

SpatialResult Spatial::step(uint32_t frame, const IQ *iq, const uint8_t *points, size_t count) {
    bool forced = false;
    if (soft_broken) {
        soft_broken = false;
        if (!iq || !have_frame || frame - last - 1 >= max_kept_gap) {
            forced = true;
            hrs_power_reset(&alarm);
        }
    }
    bool gap = forced || !iq || (have_frame && frame - last != 1);
    // A few lost Wi-Fi packets (up to 30 s) do not mean the person left: keep an occupied bed
    // occupied across the gap instead of restarting from "measuring" and then "empty".
    const bool keep_occupied = gap && iq && have_frame && occupied && frame - last <= max_kept_gap;
    if (gap) {
        floor_trace.reset();
        fall_latch.break_evidence();
        occ_count = beam_count = 0;
        sums.fill({});
        energy.fill(0);
        vote_count = 0;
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
    bool enabled = available && raw != 0 && has_map && p.raised.size != 0 && (!p.ceiling || bed_motion());
    if (!enabled || raw != 1) {
        anchor = -1;
        strong_anchor = false;
    }
    if (p.ceiling) {
        if (!enabled || !(raw == 1 || occupied || margin >= 0)) {
            support_count = 0;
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
        if (keep_occupied && available) {
            occupied = true;
            last_height = frame;
        } else
            recent_occupant = false;
    }
    // The occupant of the last minute is still in bed while the bed moves and reflects and the
    // floor beside it stays still (HRS-2026-0003, 2026-12-13/14 nights: presence fell to empty
    // with the bed moving 10-20 dB and the floor quiet, and the floor monitor raised falls on
    // the sleeper). A person on the floor moves the floor bins (2026-12-12 02:06: 6-9 dB).
    const bool recent = recent_occupant && frame - last_occupied <= recent_occupant_frames;
    const bool floor_still = !floor_moves();
    const bool bed_alive = have_motion && bed_motion() && bed_reflects() && floor_still;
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
            occupied |= frame - height_since >= 30 || (recent && bed_alive);
            r.presence = occupied ? 1 : -1;
        } else {
            has_height_since = false;
            // A person lying still can fade so far that the echo tests fail for minutes
            // (HRS-2026-0003, 2026-12-11 15:18-15:43: room power at the empty-room level,
            // 18 false floor falls on the person's own breathing). The bed still moves
            // (bed range bins >= 6 dB above the empty room; an empty room stays below 1 dB)
            // and still reflects above its baseline. Both are needed: after a fall beside the
            // bed the bins still move but the bed cells drop to the baseline (Bandicam 3266),
            // and an empty room keeps a static reflection without motion.
            // Right after a kept gap the motion window is still refilling: wait for it.
            // A sleeper can also go still in every bin while the bed keeps reflecting: hold them
            // for up to 30 s after the bed last moved, as long as the floor stays still.
            // Getting up or falling moves the floor bins and ends the hold at once; someone who
            // leaves without crossing the floor bins is reported empty at most 30 s later.
            const bool still_sleeping = have_motion && bed_reflects() && floor_still &&
                                        frame - last_bed_motion <= still_sleeper_frames;
            const bool still_in_bed = occupied && (!have_motion || (bed_motion() && bed_reflects()) ||
                                                   still_sleeping);
            if (!occupied && recent && bed_alive)
                occupied = true; // The same person stirring again: no "measuring" detour.
            if (still_in_bed || (occupied && bed_alive))
                last_height = frame;
            if (occupied && frame - last_height <= uint32_t(level >= 2 ? 15 : 30))
                r.presence = 1;
            else {
                occupied = false;
                r.presence = frame - start < uint32_t(60 + (raw == 1 ? 5 : 0)) ? -1 : 0;
            }
        }
    }
    if (r.presence == 1) {
        recent_occupant = true;
        last_occupied = frame;
        if (have_motion && bed_motion())
            last_bed_motion = frame;
    }
    HrsPowerEvent e{};
    double db = updated && p.floor.size != 0 ? 10 * std::log10(1 + floor_power) : NAN;
    if (updated) {
        r.floor = floor_trace.add(db);
        if (r.floor.raw_cdb >= 0) {
            r.floor.shape_bp = floor_shape_bp;
            r.floor.excess_bp = floor_excess_bp;
            r.floor.hot_cells = floor_hot_cells;
        }
    }
    floor_points(points, count, r.floor);
    r.floor.standing = standing(points, count);
    // Someone on the bed: points 0.3-1 m over the bed in at least half of the last 3 s. The bed
    // beam can read empty while the person lies there unseen (HRS-2026-0003, 2026-12-12 02:06:
    // such points in 74-100% of frames, 2 false floor falls on their breathing). An empty room
    // has them in under 3% of frames (2026-12-11 14:10-14:30).
    on_bed_frames = (on_bed_frames << 1) | uint32_t(bed_point(points, count));
    const bool someone_on_bed = __builtin_popcount(on_bed_frames & ((1u << 30) - 1)) >= 15;
    const bool floor_enabled = r.presence == 0 && !r.floor.standing && !someone_on_bed;
    r.floor.monitor_empty = floor_enabled;
    if (level >= 2) {
        r.fall = fast_update(frame, db, floor_enabled);
        if (level >= 3) {
            floor_bits = (floor_bits << 1) | uint32_t(floor_enabled && (r.floor.low_points > 0 || floor_moves()));
            if (!floor_enabled) l3alerted = false;
            if (!l3alerted && (floor_bits & 1023u) == 1023u) { r.fall = 1; l3alerted = true; }
        }
        if (level >= 4) {
            const int side = bed_side(points, count);   // -1 no bed point, 0 centre, 1 edge
            edge_bits = (edge_bits << 1) | uint32_t(side == 1);
            const uint32_t win = (1u << 30) - 1;
            if (someone_on_bed && __builtin_popcount(edge_bits & win) >= 20 &&
                (!edge_any || frame - last_edge > 600)) {
                r.fall = 1;
                edge_event = true;
                edge_any = true;
                last_edge = frame;
            }
        }
    } else
        r.fall = hrs_power_update(&alarm, frame, db, floor_enabled, 0, &e);
    floor_low_frames = (floor_low_frames << 1) | uint32_t(floor_level_point(points, count));
    if (p.ceiling && !edge_event) {
        const bool someone_low = __builtin_popcount(floor_low_frames & ((1u << 30) - 1)) >= 10;
        if (r.fall && !someone_low) {
            if (!fall_waiting) fall_wait_since = frame;
            fall_waiting = true;
            r.fall = 0;
        } else if (fall_waiting && someone_low) {
            r.fall = 1;
        }
        if (r.fall || !floor_enabled || frame - fall_wait_since > 50) fall_waiting = false;
    }
    r.fall_code = fall_latch.update(r.fall != 0, gap || !available ? -1 : r.presence,
                                   r.floor, available && updated, edge_event ? 300 : 0);
    edge_event = false;
    return r;
}
} // namespace hrs

namespace hrs {
static double spread6(const double *v) {
    double s[6];
    for (int i = 0; i < 6; ++i) s[i] = v[i];
    std::sort(s, s + 6);
    return (s[5] - (s[5] - s[4]) * .5) - (s[1] - (s[1] - s[0]) * .5);
}
static bool turns6(const double *v) {
    bool up = false, down = false;
    for (int i = 1; i < 6; ++i) {
        const double d = v[i] - v[i - 1];
        up |= d >= .04;
        down |= d <= -.04;
    }
    return up && down && spread6(v) >= .125;
}
// The floor power test of empty_power_fall.c on half the window: 6 samples over 2.5 s.
int Spatial::fast_update(uint32_t frame, double db, bool enabled) {
    if (!enabled) { fcount = fnext = 0; falerted = false; return 0; }
    if (!std::isfinite(db)) return 0;
    if (fcount) {
        const uint32_t gap = frame - ffr[(fnext + 11) % 12];
        if (!gap || gap > 5) fcount = fnext = 0;
    }
    fdb[fnext] = db; ffr[fnext] = frame; fnext = (fnext + 1) % 12;
    if (fcount < 12) ++fcount;
    if (fcount < 6) return 0;
    const unsigned start = (fnext + 12 - 6) % 12;
    if (frame - ffr[start] < 25) return 0;
    double v[6];
    for (int i = 0; i < 6; ++i) v[i] = fdb[(start + i) % 12];
    const double width = spread6(v);
    if (falerted) { if (width < .25) falerted = false; return 0; }
    double limit = .25;
    if (fcount == 12) {
        double b[6];
        for (int i = 0; i < 6; ++i) b[i] = fdb[(fnext + i) % 12];
        limit = std::max(limit, 1.5 * spread6(b));
    }
    if (width < limit || std::fabs(v[1] - v[0]) < .04 || std::fabs(v[5] - v[4]) < .04) return 0;
    for (int i = 0; i < 4; i += 2)
        if (std::max(std::fabs(v[i + 1] - v[i]), std::fabs(v[i + 2] - v[i + 1])) < .04) return 0;
    if (!turns6(v)) return 0;
    falerted = true;
    return 1;
}
// Mean sideways position of points 0.3-1 m over the bed area (incl. the side margin):
// -1 none, 1 within 15 cm of a long side or beyond it, 0 nearer the middle.
int Spatial::bed_side(const uint8_t *points, size_t count) const {
    if (!p.ceiling) return -1;
    const auto &a = p.bounds;
    double sum = 0;
    int n = 0;
    for (size_t i = 0; i < count; ++i) {
        Point q;
        std::memcpy(q.data(), points + i * sizeof(q), sizeof(q));
        if (double(q[0]) * q[0] + double(q[1]) * q[1] + double(q[2]) * q[2] > 3.5 * 3.5) continue;
        Vec3 room = p.origin;
        for (int r = 0; r < 3; ++r)
            for (int c = 0; c < 3; ++c) room[r] += p.rotation[3 * r + c] * q[c];
        if (room[1] < a[2] || room[1] > a[3] || room[2] < .3 || room[2] > 1) continue;
        if (room[0] < a[0] - a[4] || room[0] > a[1] + a[4]) continue;
        sum += room[0];
        ++n;
    }
    if (!n) return -1;
    const double x = sum / n;
    return x < a[0] + .15 || x > a[1] - .15 ? 1 : 0;
}
} // namespace hrs
