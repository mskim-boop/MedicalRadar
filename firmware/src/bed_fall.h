#ifndef HRS_BED_FALL_H
#define HRS_BED_FALL_H

#include "patient_core.h"
#include <stddef.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    double x, y, z, yaw, pitch, roll;
    double left, right, front, back, margin, height;
} HrsBedConfig;

enum HrsBedPhase {
    HRS_BED_UNCONFIGURED, HRS_BED_WAITING, HRS_BED_LEARNING,
    HRS_BED_READY, HRS_BED_RESOURCE_ERROR
};

enum HrsBedEvidence {
    HRS_BED_NO_EVENT, HRS_BED_POINT_COUNT, HRS_BED_HEIGHT_VARIATION,
    HRS_BED_HEIGHT_SHIFT, HRS_BED_FLOOR_RETURN, HRS_BED_HEIGHT_POWER
};

typedef struct {
    int phase, pending, evidence;
    uint32_t motion_frame, hold_frames;
    double floor_power_db; /* NaN until the first complete power block. */
} HrsBedResult;

int hrs_bed_configure(const HrsBedConfig *config);
void hrs_bed_break_stream(void);
size_t hrs_bed_profile_size(void);
int hrs_bed_read_profile(const uint8_t *profile, size_t size);
int hrs_bed_write_profile(uint8_t *profile, size_t size);
HrsBedResult hrs_bed_step(uint32_t frame, const int16_t *iq, const PMPoint *points, size_t count);
int hrs_bed_phase(void);
#ifdef HRS_SERVER_EMPTY
unsigned hrs_bed_training_frames(void);
double hrs_bed_new_floor_db(void);
int hrs_bed_standing(const PMPoint *points,size_t count,const double *motion_excess);
#endif
#ifdef HRS_HYBRID
void hrs_below_reset(void);
int hrs_below_step(uint32_t frame,const double *power,double middle,int existing,uint32_t *start,uint32_t *hold);
#endif
double hrs_bed_local_height(void);
#ifdef HRS_HYBRID
const double *hrs_bed_mattress_point(void);
bool hrs_bed_mattress_grid_point(double x,double y,double z,const double *anchor);
#endif

#ifdef __cplusplus
}
#endif
#endif
