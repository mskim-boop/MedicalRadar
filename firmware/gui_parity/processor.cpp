#include "processor.hpp"
#include "hil_trace.hpp"
#include "../src/sensor_profile.h"
#include <cstring>

namespace hrs {
static uint32_t u32(const uint8_t *p) {
    return uint32_t(p[0]) | uint32_t(p[1]) << 8 | uint32_t(p[2]) << 16 | uint32_t(p[3]) << 24;
}
namespace {
struct ProfileReader {
    const uint8_t *data;
    size_t size;
    bool read(void *dest, size_t n) {
        if (n > size) return false;
        std::memcpy(dest, data, n);
        data += n;
        size -= n;
        return true;
    }
    template <class T> bool array(ProfileArray<T> &dest, size_t n) {
        if (n > size / sizeof(T)) return false;
        dest = {data, n};
        data += n * sizeof(T);
        size -= n * sizeof(T);
        return true;
    }
    template <class T> bool vector(ProfileArray<T> &dest, size_t limit) {
        uint32_t count;
        return read(&count, sizeof(count)) && count <= limit && array(dest, count);
    }
};
}

bool load_profile(const uint8_t *data, size_t size, Profile &dest) {
    if (!data || size < 16 || std::memcmp(data, "HGP2", 4)) return false;
    Profile p;
    if (u32(data + 4) != p.directions || u32(data + 8) > 1 || u32(data + 12) != 1) return false;
    p.ceiling = u32(data + 8) != 0;
    constexpr size_t cells = bins * Profile::directions;
    ProfileReader r{data + 16, size - 16};
    double limits[3];
    if (!r.read(p.bounds.data(), sizeof(p.bounds)) || !r.read(p.origin.data(), sizeof(p.origin)) ||
        !r.read(p.rotation.data(), sizeof(p.rotation)) || !r.read(p.center.data(), sizeof(p.center)) ||
        !r.read(p.scale.data(), sizeof(p.scale)) || !r.read(p.motion_max.data(), sizeof(p.motion_max)) ||
        !r.read(limits, sizeof(limits)) || !r.array(p.steering, p.directions * antennas) ||
        !r.array(p.baseline, cells) || !r.read(&p.baseline_median, sizeof(p.baseline_median)) ||
        !r.vector(p.floor, cells) || !r.vector(p.raised, p.ceiling ? p.ceiling_raised_limit : cells) ||
        !r.array(p.offsets, p.raised.size + 1) || !r.vector(p.neighbors, p.ceiling ? 0x10000 : 0x40000) ||
        !r.vector(p.masked, 2048) || r.size)
        return false;
    if (p.offsets[0] || p.offsets[p.raised.size] != p.neighbors.size) return false;
    for (const auto *a : {&p.floor, &p.raised})
        for (size_t i = 0; i < a->size; ++i)
            if ((*a)[i] >= cells || (i && (*a)[i-1] >= (*a)[i])) return false;
    for (size_t i = 0; i < p.raised.size; ++i) {
        size_t start = p.offsets[i], end = p.offsets[i+1];
        if (start > end || end > p.neighbors.size) return false;
        for (size_t j = start; j < end; ++j)
            if (p.neighbors[j] >= p.raised.size || (j > start && p.neighbors[j-1] >= p.neighbors[j]))
                return false;
    }
    for (auto scale : p.scale)
        if (!(scale >= 2) || !std::isfinite(scale)) return false;
    p.power_empty = limits[0];
    p.power_present = limits[1];
    p.motion_empty = limits[2];
    p.has_empty = p.ready = true;
    dest = p;
    return true;
}

uint32_t crc32_ieee(const uint8_t *data, size_t n) {
    uint32_t crc = 0xffffffff;
    while (n--) {
        crc ^= *data++;
        for (int i = 0; i < 8; ++i) crc = (crc >> 1) ^ ((crc & 1) ? 0xedb88320 : 0);
    }
    return ~crc;
}

bool load_partition_profile(const uint8_t *base, size_t available, Profile &profile) {
    constexpr size_t header = 44;
    if (!base || available < header || std::memcmp(base, "HRP2", 4))
        return false;
    unsigned size = u32(base+4);
    if (size < 16 || size > available-header)
        return false;
    constexpr auto expected = SENSOR_PROFILE_SHA256;
    auto hex = [](char ch) { return ch <= '9' ? ch - '0' : ch - 'a' + 10; };
    for (unsigned i = 0; i < 32; ++i)
        if (base[12+i] != uint8_t((hex(expected[2*i]) << 4) | hex(expected[2*i+1])))
            return false;
    return crc32_ieee(base+header, size) == u32(base+8) &&
           load_profile(base+header, size, profile) && profile.ceiling;
}

int wire_rate(double value) {
    if (!std::isfinite(value))
        return -1;
    double scaled = value*10;
    int lower = int(std::floor(scaled));
    const double rest = scaled-lower;
    return lower + (rest > .5 || (rest == .5 && (lower & 1)));
}

bool Processor::decode_spatial(const uint8_t *packet, size_t size, Measurement &out, VitalInput *input,
                               FloorReading *floor) {
    const uint8_t magic[] = {2, 1, 4, 3, 6, 5, 8, 7};
    if (!initialized() || !packet || size < 40 || size > max_packet || std::memcmp(packet, magic, 8) ||
        u32(packet + 12) != size)
        return false;
    auto frame = u32(packet + 20), count = u32(packet + 28), tlvs = u32(packet + 32);
    if (tlvs > 16 || count > 512)
        return false;
    size_t pos = 40;
    bool heat = false;
    const uint8_t *points = nullptr;
    for (uint32_t k = 0; k < tlvs; ++k) {
        if (size - pos < 8)
            return false;
        auto type = u32(packet + pos), length = u32(packet + pos + 4);
        pos += 8;
        if (length > size - pos)
            return false;
        const auto *data = packet + pos;
        if (type == 1) {
            if (length / 16 != count || length % 16 || points)
                return false;
            static_assert(sizeof(Point) == 16, "TI point layout");
            points = data;
            for (size_t i = 0; i < length; i += sizeof(float)) {
                float value;
                std::memcpy(&value, points + i, sizeof(value));
                if (!std::isfinite(value))
                    return false;
            }
        }
        if (type == 8) {
            if (length != iq.size() * 4 || heat)
                return false;
            std::memcpy(iq.data(), data, length);
            heat = true;
        }
        pos += length;
    }
    if (count && !points)
        return false;
    HRS_TIME_START(spatial);
    auto state = spatial->step(frame, heat ? &iq : nullptr, points, count);
    HRS_TIME_STOP(spatial);
    out = {frame, state.presence, state.fall, state.fall_code, {}};
    if (floor) *floor = state.floor;
    if (state.presence == 1 && input) Vitals::prepare(iq, *input);
    return true;
}
bool Processor::process_packet(const uint8_t *packet, size_t size, Measurement &out) {
    VitalInput input;
    if (!decode_spatial(packet, size, out, &input)) return false;
    measure_vitals(out, input);
    return true;
}
} // namespace hrs
