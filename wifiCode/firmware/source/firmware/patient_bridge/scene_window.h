#pragma once
#include <stdint.h>
#include <stddef.h>
#ifdef __cplusplus
extern "C" {
#endif
enum { WINDOW = 20, UNCERTAIN = -1, EMPTY = 0, PRESENT = 1 };
typedef struct { double z, raw, residual; } Sample;
typedef struct {
    Sample sample[WINDOW];
    uint8_t frame_low[WINDOW];
    uint32_t last, since;
    unsigned count, next;
    int state, pending;
    double empty_db;
} Scene;

size_t hrs_scene_bytes(void);
void hrs_scene_reset(Scene *s);
int hrs_scene_step(Scene *s,uint32_t frame,double height,double raw,double residual,double upper);
#ifdef __cplusplus
}
#endif
