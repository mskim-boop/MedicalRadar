#pragma once

#ifdef HRS_WIFI_RAW
#include <stddef.h>
#include <stdint.h>

const char *wifiRawStart();
const char *wifiRawConfigure(const char *encoded);
void wifiRawDescribe(char *buffer, size_t length);
void wifiRawStats(char *buffer, size_t length);
void wifiRawEnqueue(const uint8_t *bytes, size_t length);
void wifiRawGap();
void wifiRawFlushIdle();
#endif
