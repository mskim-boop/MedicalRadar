/* Ubuntu ScenePresence at 10 Hz. Inputs are zone height and linear floor powers. */
#include <math.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>

#include "scene_window.h"

size_t hrs_scene_bytes(void) { return sizeof(Scene); }

void hrs_scene_reset(Scene *s) {
    memset(s, 0, sizeof(*s));
    s->state = s->pending = UNCERTAIN;
    s->empty_db = NAN;
}

/* 20 entries at most. Keep the approach allocation-free. */
static void insert(double *sorted, unsigned *size, double value) {
    if (!isfinite(value)) return;
    unsigned pos = (*size)++;
    while (pos && sorted[pos-1] > value) {
        sorted[pos] = sorted[pos-1];
        --pos;
    }
    sorted[pos] = value;
}

static double quantile(const double *v, unsigned n, double q) {
    double position = (n-1)*q;
    unsigned low = (unsigned)position;
    if (low + 1 == n) return v[low];
    double frac = position - low, delta = v[low+1] - v[low];
    return frac < .5 ? v[low]+frac*delta : v[low+1]-(1-frac)*delta;
}

static double spread(const double *v, unsigned n) {
    return n < 10 ? 0 : quantile(v, n, .9)-quantile(v, n, .1);
}

int hrs_scene_step(Scene *s, uint32_t frame, double height, double raw, double residual, double upper) {
    if (s->count && frame - s->last >= WINDOW) hrs_scene_reset(s);
    s->last = frame;
    s->sample[s->next] = (Sample){height, 10*log10(1+raw), 10*log10(1+residual)};
    s->frame_low[s->next] = (uint8_t)frame;
    s->next = (s->next + 1) % WINDOW;
    if (s->count < WINDOW) ++s->count;
    unsigned head = (WINDOW + s->next - s->count) % WINDOW;
    /* Retained samples were <20 frames old. Any jump >=20 already reset the
       window, so even before eviction the real age fits in one byte. */
    while (s->count && (uint8_t)(frame - s->frame_low[head]) >= WINDOW) {
        --s->count;
        head = (head + 1) % WINDOW;
    }
    if (s->count < 15) return s->state;
    double heights[WINDOW], raws[WINDOW], residuals[WINDOW];
    unsigned nh = 0, nr = 0, nd = 0, high = 0;
    for (unsigned i = 0; i < s->count; ++i) {
        const Sample *v = &s->sample[(head+i) % WINDOW];
        insert(heights, &nh, v->z);
        insert(raws, &nr, v->raw);
        insert(residuals, &nd, v->residual);
        high += v->z >= upper;
    }
    int changing = spread(raws,nr) >= .5 || spread(residuals,nd) >= 3;
    double power = nr >= 10 ? quantile(raws,nr,.5) : NAN;
    int remains = s->state == PRESENT && nh >= 10 && s->empty_db - power >= 1.8;
    int evidence = UNCERTAIN;
    if (high >= 10 || (changing && spread(heights,nh) >= .018) || remains) evidence = PRESENT;
    else if (isfinite(power) && high <= 2 && !(changing && nh >= 4)) evidence = EMPTY;
    if (s->pending != evidence) {
        s->pending = evidence;
        s->since = frame;
    }
    if (evidence != UNCERTAIN && frame - s->since >= 30) s->state = evidence;
    if (s->state == EMPTY && evidence == EMPTY && !changing && frame - s->since >= 60)
        s->empty_db = isfinite(s->empty_db) ? .995*s->empty_db+.005*power : power;
    return s->state;
}
