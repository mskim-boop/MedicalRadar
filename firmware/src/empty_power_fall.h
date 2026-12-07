#ifndef HRS_EMPTY_POWER_FALL_H
#define HRS_EMPTY_POWER_FALL_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Frame numbers use the 10 Hz TI clock. Provide dB only on a new 5-frame
 * floor-map update; use NaN otherwise. Run the enable gate every frame. */
typedef struct {
    double power[22];
    uint32_t frames[22];
    unsigned count, next, alerted;
} HrsEmptyPower;

typedef struct {
    uint32_t start_frame, hold_frames;
    double spread_db, limit_db;
} HrsPowerEvent;

void hrs_power_reset(HrsEmptyPower *state);
int hrs_power_update(HrsEmptyPower *state, uint32_t frame, double residual_db,
                     int enabled, int existing_event, HrsPowerEvent *event);
/* The same 5-second P90-P10 spread as the GUI, with a separate clear limit. */
int hrs_power_quiet(const HrsEmptyPower *state, double max_spread_db);

#ifdef __cplusplus
}
#endif
#endif
