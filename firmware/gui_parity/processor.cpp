#include "processor.hpp"
#include <cstring>

namespace hrs {
static uint32_t u32(const uint8_t *p) {
    return uint32_t(p[0]) | uint32_t(p[1]) << 8 | uint32_t(p[2]) << 16 | uint32_t(p[3]) << 24;
}

bool Processor::process_packet(const uint8_t *packet, size_t size, Measurement &out) {
    const uint8_t magic[] = {2, 1, 4, 3, 6, 5, 8, 7};
    if (!packet || size < 40 || size > 65536 || std::memcmp(packet, magic, 8) ||
        u32(packet + 12) != size)
        return false;
    auto frame = u32(packet + 20), count = u32(packet + 28), tlvs = u32(packet + 32);
    if (tlvs > 16)
        return false;
    size_t pos = 40;
    bool heat = false;
    points.clear();
    for (uint32_t k = 0; k < tlvs; ++k) {
        if (size - pos < 8)
            return false;
        auto type = u32(packet + pos), length = u32(packet + pos + 4);
        pos += 8;
        if (length > size - pos)
            return false;
        const auto *data = packet + pos;
        if (type == 1) {
            if (length / 16 != count || length % 16)
                return false;
            static_assert(sizeof(Point) == 16, "TI point layout");
            points.resize(count);
            if (count)
                std::memcpy(points.data(), data, length);
            for (const auto &q : points)
                for (float value : q)
                    if (!std::isfinite(value))
                        return false;
        }
        if (type == 8) {
            if (length != iq.size() * 4)
                return false;
            std::memcpy(iq.data(), data, length);
            heat = true;
        }
        pos += length;
    }
    auto state = spatial.step(frame, heat ? &iq : nullptr, points);
    out = {frame, state.presence, state.fall, vitals.step(frame, heat ? &iq : nullptr, state.presence)};
    return true;
}
} // namespace hrs
