#pragma once
#include "bed_fall.h"
struct HybridSite {
    HrsBedConfig geometry;
    const uint8_t *point_profile;
    size_t point_bytes;
    unsigned rows, directions;
    const uint8_t *range_bins;
    // Negative sign bit marks cells in the floor region, magnitude is its limit.
    const float *signed_limits;
    const uint8_t *left_bits;
    const float *steering; // directions x 12 x (real,imag)
};
struct HybridResult {
    int presence, alarm, event;
    uint32_t motion_frame, hold_frames;
};
extern "C" {
int hybrid_begin(const HybridSite *site);
int hybrid_boot(const HybridSite *site,float *writable_limits);
int hybrid_boot_phase();
unsigned hybrid_progress();
unsigned hybrid_error();
void hybrid_break();
void hybrid_ack();
HybridResult hybrid_step(uint32_t frame,const int16_t *iq,const PMPoint *points,size_t count);
}
