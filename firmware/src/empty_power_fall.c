/* Ubuntu bed v0.1.3 EmptyFloorPowerFall. No heap or persistent flash access. */
#include "empty_power_fall.h"
#include <math.h>
#include <string.h>

enum { SAMPLE_COUNT = 11, HISTORY = 22, BLOCK = 5, HOLD = 50 };

void hrs_power_reset(HrsEmptyPower *state) {
    memset(state, 0, sizeof(*state));
}

/* Only 6 or 11 observations are used. Match NumPy's linear quantiles. */
static double spread(const double *values, unsigned n) {
    double sorted[SAMPLE_COUNT];
    for (unsigned i = 0; i < n; ++i) {
        unsigned pos = i;
        while (pos && sorted[pos - 1] > values[i]) {
            sorted[pos] = sorted[pos - 1];
            --pos;
        }
        sorted[pos] = values[i];
    }
    if (n == SAMPLE_COUNT)
        return sorted[9] - sorted[1];
    const double low = sorted[1] - (sorted[1] - sorted[0]) * 0.5;
    const double high = sorted[5] - (sorted[5] - sorted[4]) * 0.5;
    return high - low;
}

static int turns(const double *values) {
    int rising = 0, falling = 0;
    for (unsigned i = 1; i < 6; ++i) {
        double step = values[i] - values[i - 1];
        rising |= step >= 0.04;
        falling |= step <= -0.04;
    }
    return rising && falling && spread(values, 6) >= 0.125;
}

int hrs_power_quiet(const HrsEmptyPower *s, double max_spread_db) {
    if (s->count < SAMPLE_COUNT) return 0;
    unsigned start = (s->next + HISTORY - SAMPLE_COUNT) % HISTORY;
    if (s->frames[(s->next + HISTORY - 1) % HISTORY] - s->frames[start] != HOLD) return 0;
    double values[SAMPLE_COUNT];
    for (unsigned i = 0; i < SAMPLE_COUNT; ++i)
        values[i] = s->power[(start + i) % HISTORY];
    return spread(values, SAMPLE_COUNT) < max_spread_db;
}

int hrs_power_update(HrsEmptyPower *s, uint32_t frame, double db,
                     int enabled, int existing_event, HrsPowerEvent *event) {
    if (!enabled) {
        s->count = s->next = s->alerted = 0;
        return 0;
    }
    if (existing_event) s->alerted = 1;
    if (!isfinite(db)) return 0;
    if (s->count) {
        uint32_t gap = frame - s->frames[(s->next + HISTORY - 1) % HISTORY];
        if (!gap || gap > BLOCK) s->count = s->next = 0;
    }
    s->power[s->next] = db;
    s->frames[s->next] = frame;
    s->next = (s->next + 1) % HISTORY;
    if (s->count < HISTORY) ++s->count;
    if (s->count < SAMPLE_COUNT) return 0;
    const unsigned start = (s->next + HISTORY - SAMPLE_COUNT) % HISTORY;
    const uint32_t held = frame - s->frames[start];
    if (held < HOLD) return 0;

    double values[SAMPLE_COUNT];
    for (unsigned i = 0; i < SAMPLE_COUNT; ++i)
        values[i] = s->power[(start + i) % HISTORY];
    const double width = spread(values, SAMPLE_COUNT);
    if (s->alerted) {
        if (width < 0.25) s->alerted = 0;
        return 0;
    }
    double limit = 0.25;
    if (s->count == HISTORY) {
        double baseline[SAMPLE_COUNT];
        for (unsigned i = 0; i < SAMPLE_COUNT; ++i)
            baseline[i] = s->power[(s->next + i) % HISTORY];
        limit = fmax(limit, 1.5 * spread(baseline, SAMPLE_COUNT));
    }
    if (width < limit || fabs(values[1] - values[0]) < 0.04 ||
        fabs(values[10] - values[9]) < 0.04) return 0;
    for (unsigned i = 0; i < 10; i += 2)
        if (fmax(fabs(values[i+1]-values[i]), fabs(values[i+2]-values[i+1])) < 0.04)
            return 0;
    if (!turns(values) || !turns(values + 5)) return 0;
    s->alerted = 1;
    event->start_frame = s->frames[start];
    event->hold_frames = held;
    event->spread_db = width;
    event->limit_db = limit;
    return 1;
}
