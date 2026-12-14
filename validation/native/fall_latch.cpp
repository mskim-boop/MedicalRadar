#include "../../firmware/gui_parity/model.hpp"
#include <cassert>
#include <iostream>
#include <string>

using namespace hrs;

int main(int argc, char **argv) {
    FallLatch latch;
    if (argc == 2 && std::string(argv[1]) == "--trace") {
        unsigned frame, past = 0;
        int event, presence, raw, spread, shape, excess, hot, low, below, upright;
        bool first = true;
        while (std::cin >> frame >> event >> presence >> raw >> spread >> shape >> excess >> hot >> low >> below >> upright) {
            FloorReading floor;
            // Archived wire spreads are rounded, so do not assume a reported 0.25 dB was below the limit.
            floor.quiet_5s = spread >= 0 && spread < 25;
            const bool discontinuity = !first && frame-past != 1;
            if (discontinuity) latch.break_evidence();
            std::cout << frame << ' ' << int(latch.update(event != 0, discontinuity ? -1 : presence, floor, raw >= 0)) << '\n';
            past = frame;
            first = false;
        }
        return !std::cin.eof() || first;
    }

    const FloorReading unavailable;
    FloorReading quiet;
    quiet.quiet_5s = true;
    // Point fields other than standing must not affect the product rule; standing has its own
    // test below.
    quiet.low_points = 9;
    quiet.below_points = 3;
    quiet.raw_cdb = 10000;
    assert(latch.update(true, 0, quiet, true) == fall_latched);
    assert(latch.update(false, 1, unavailable, false) == fall_cleared_presence);
    latch.restore(fall_latched);
    for (int i = 0; i < 100; ++i) assert(latch.update(false, -1, unavailable, false) == fall_latched);
    for (int i = 0; i < 4; ++i) assert(latch.update(false, 0, quiet, true) == fall_latched);
    assert(latch.update(false, 0, unavailable, true) == fall_latched); // Active or invalid new map resets the hold.
    for (int i = 0; i < 4; ++i) assert(latch.update(false, 0, quiet, true) == fall_latched);
    latch.break_evidence(); // Gap discards the partial hold.
    for (int i = 0; i < 4; ++i) assert(latch.update(false, -1, quiet, true) == fall_latched);
    assert(latch.update(false, -1, quiet, true) == fall_cleared_floor); // Valid floor proof, not unknown alone.

    FloorTrace trace;
    latch.restore(fall_latched);
    for (int i = 0; i < 14; ++i) {
        const auto reading = trace.add(88.5); // Cold boot, high absolute level, constant floor.
        assert(reading.quiet_5s == (i >= 10));
        assert(latch.update(false, 0, reading, true) == fall_latched);
    }
    assert(latch.update(false, 0, trace.add(88.5), true) == fall_cleared_floor);
    trace.reset();
    for (int i = 0; i < 10; ++i) trace.add(i%2 ? 71.25 : 71.);
    const auto equal = trace.add(71.);
    assert(equal.spread_cdb == 25 && !equal.quiet_5s);
    assert(!trace.add(NAN).quiet_5s);
    assert(trace.add(71.).spread_cdb == -1);

    latch.restore(fall_latched);
    for (int i = 0; i < 4; ++i) assert(latch.update(false, 0, quiet, true) == fall_latched);
    assert(latch.update(true, 0, quiet, true) == fall_latched); // Repeat alarm resets evidence.
    for (int i = 0; i < 4; ++i) assert(latch.update(false, 0, quiet, true) == fall_latched);
    assert(latch.update(false, 0, quiet, true) == fall_cleared_floor);

    // Standing up within 12 s of the alert clears it after 3 standing frames, without delaying
    // the alert. Later, or after a restored latch, standing does not clear it.
    FloorReading upright;
    upright.standing = true;
    assert(latch.update(true, 0, unavailable, true) == fall_latched);
    assert(latch.update(false, 0, upright, false) == fall_latched);
    assert(latch.update(false, -1, unavailable, false) == fall_latched);
    assert(latch.update(false, 0, upright, false) == fall_latched);
    assert(latch.update(false, 0, upright, false) == fall_cleared_standing);
    assert(latch.update(true, 0, unavailable, true) == fall_latched);
    for (int i = 0; i < FallLatch::standing_window; ++i)
        assert(latch.update(false, 0, unavailable, false) == fall_latched);
    for (int i = 0; i < 5; ++i) assert(latch.update(false, 0, upright, false) == fall_latched);
    latch.restore(fall_latched);
    for (int i = 0; i < 5; ++i) assert(latch.update(false, 0, upright, false) == fall_latched);
    assert(latch.update(true, 0, unavailable, true) == fall_latched); // A new alert counts again.
    for (int i = 0; i < 2; ++i) assert(latch.update(false, 0, upright, false) == fall_latched);
    assert(latch.update(false, 0, upright, false) == fall_cleared_standing);
}
