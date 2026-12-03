#pragma once
#include "model.hpp"

namespace hrs {
struct Measurement {
    uint32_t frame;
    int presence; // -1 unknown, 0 empty, 1 present
    int fall;     // event on this frame
    Rates rates;  // NaN represents an unavailable measurement
};

// Construct once with a completed installation profile that outlives this processor.
// Feed complete little-endian TI UART packets in arrival order. All state is per instance.
class Processor {
    Spatial spatial;
    Vitals vitals;
    IQ iq;
    std::vector<Point> points;

  public:
    explicit Processor(const Profile &profile) : spatial(profile) {}
    bool process_packet(const uint8_t *packet, size_t size, Measurement &out);
};
} // namespace hrs
