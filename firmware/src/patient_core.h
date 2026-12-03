#ifndef PATIENT_CORE_H
#define PATIENT_CORE_H
#include <stdint.h>
#define PM_BINS 128
#define PM_RX 4
#define PM_WINDOW 400
#ifdef __cplusplus
extern "C" {
#endif
typedef struct { float x,y,z,velocity; } PMPoint;
typedef struct { float height,pitch,yaw,left,right,front,back,bed_height,side; uint32_t revision; } PMConfig;
typedef struct { int heart10,breath10,presence,fall,quality,range_mm; uint32_t frame,vital_seq,revision; } PMResult;
void pm_reset(void);
int pm_config(const PMConfig *config);
PMResult pm_step(uint32_t frame,const int16_t *imag_real,int antennas,const PMPoint *points,int count,float range_step);
int pm_selftest(void);
#ifdef __cplusplus
}
#endif
#endif
