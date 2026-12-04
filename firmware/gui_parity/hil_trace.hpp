#pragma once

#ifdef HRS_HIL
#include <esp_timer.h>
#include <freertos/FreeRTOS.h>
#include <cstdint>
namespace hrs {
struct HilTrace {
    uint32_t spatial, append, rank, breath, heart, iterations[2];
};
extern HilTrace hil_trace;
inline uint32_t hil_now() { return uint32_t(esp_timer_get_time()); }
}  // namespace hrs
#define HRS_TIME_START(stage) const auto hil_##stage = hrs::hil_now()
#define HRS_TIME_STOP(stage) hrs::hil_trace.stage += hrs::hil_now() - hil_##stage
#define HRS_VMD_ITER() (++hrs::hil_trace.iterations[xPortGetCoreID()])
#else
#define HRS_TIME_START(stage) (void)0
#define HRS_TIME_STOP(stage) (void)0
#define HRS_VMD_ITER() (void)0
#endif
