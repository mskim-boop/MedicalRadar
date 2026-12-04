# CHG-0002 · COM3 GUI parity refactor progress

## Baseline · 2026-12-03

- Clean worktree at `1caddd8`. The `firmware/gui_parity/` port is tracked, not an untracked attempt. Retain it as the shared implementation. Its independent replay matches all 3,080 sample frames, including the wall reference, but it is not in the original COM3 image.
- The starting PlatformIO COM3 preview builds at 95,308/327,680 B RAM and 325,433/1,966,080 B Flash. Its per-frame replay fails as follows.

| Sample | Frames | Presence | Heart | Respiration | Fall |
|---|---:|---:|---:|---:|---:|
| empty_forward | 220 | 160 | 0 | 0 | 0 |
| empty_centered | 520 | 334 | 0 | 0 | 0 |
| lying_forward | 1,800 | 1,706 | 811 | 951 | 4 |
| standing_left | 240 | 170 | 0 | 0 | 0 |

- The prior parity C++ implementation cannot hold its 633,600 B raw I/Q history on the target, even without the map and spectrum workspace. History was allocated on the heap. No evidence of a board-side failure trace in the current tree.
- `verify.py --samples-only` exits 0. Next: stream the five-frame spatial map by range, use flash-backed calibration, compact the vital history and bound/rationalize spectrum working storage, then wire the same processor into replay and device.

## Presence and fall · shared spatial processing

- Mapped HGP2 installation data and precomputed adjacency replace mutable full-grid baseline/neighbor copies. Beam power streams one range at a time, using four saved compact I/Q blocks. Raised-cell power and the floor sum feed the prior C++ GUI state machines.
- Presence and fall mismatches dropped to 0 in each ceiling case and the wall reference retained its alert at 14.309 s. This milestone still used the oversized vital port. The old COM3 preview build was unchanged at this stage.

## Vitals · bounded replay

- Fixed-width differential phase alone did not preserve the lying trace (raw rates differed on 911 heart and 1,001 respiration frames in the first experiment); it was discarded, not used as a replacement reference.
- Implemented a bounded block representation: a CRC-independent 81,920 B Rice-coded exact-I/Q reservoir, adaptive 8-row precision band, coarse histories for other paths, the same search and continuity logic, and fixed spectral work areas. No reference files, tolerances, or compare counts changed.
- `--require-gui-match` now passes: per-case mismatches in presence/heart/respiration/fall are 0/0/0/0 for empty_forward, empty_centered, lying_forward, and standing_left (2,780 frames); lying HR/RR availability remains 811/951. Peak exact-I/Q reservoir occupancy on lying is 74,515 B, with 0 overruns. The extra wall replay and the independent GUI tests still pass.

## COM3 integration

- PlatformIO now compiles the shared core. The Arduino layer maps an HRP2 calibration from the unused SPIFFS slot, validates the profile CRC/digest, emits BM1, and reports heap/stack/latency counters. No serial port was opened. The SDK Bluetooth reservation is explicitly released before profile allocation.
- First linked integration: 39,972 B static RAM and 375,581 B Flash. The split-history/flash-profile build after reserving deterministic static workspace linked at 89,692 B static DRAM and 388,201 B Flash (before the final small optimizations).
- Next: rerun all checks on the finalized files, confirm the segmented DRAM/IRAM budget, package the exact bin and SHA-256, and record the hardware-only checks.

## Final offline verification and release

- COM3 build exits 0 at 89,692 B static DRAM and 379,657 B Flash. Final image is 380,016 B with a valid ESP32 checksum/hash and 1,586,064 B free in the app slot. The DRAM budget is 259,700 B including stacks and SDK/driver allowances, leaving 67,980 B (20.7%) estimated headroom.
- Strict unchanged comparison exits 0 for all four ceiling cases: 0/0/0/0 each (2,780 frames). Samples-only, independent GUI, five-sample raw-output replay, 1,785-frame gap/wrap replay and wire guard tests all exit 0. The highest exact I/Q pool occupancy is 74,515 of 81,920 B with zero overruns on ceiling samples.
- Packaged and rehashed `releases/medicalradar-com3-refactor-1/firmware.bin`. Updated summary, handoff and final report. Remaining work is authorized board-only boot, site HRP2 provisioning, throughput/stack measurement and real ceiling-fall sensitivity. No COM port was opened, flash written, commit made, or push performed.

## 2026-12-04 · COM3 real-time follow-up

- Coordinator live baseline: empty, 10 Hz and 79.310 ms max, versus 9,196.740 ms max when occupied, with 90 fewer rows over 90 s, gaps, and 1,788 B minimum stack. COM3 now authorized. App-only serial writes use ROM loader `--no-stub` and a subprocess hard timeout.
- Implemented HIL raw-TI replay through the production Processor, with CRC-checked centered slot, a compile-time embedded forward calibration (without touching the centered profile slot), per-frame stage timing, stack/heap and fault counters. First app-only HIL flash succeeded and passed the profile handshake. The 512 B USB RX ring did not receive its first large packet reliably. The next build adds a full-packet RX ring, readiness ACK and a bounded input timeout.
- Initial same-algorithm optimizations pass host strict parity: O3 application code, bitwise Rice extraction, log-domain reductions for rank, float angle path, table-driven Hann/FFT, explicit float complex products and VMD reciprocal. Next: board timing after RX fix, then remove any remaining real-time bottlenecks without changing rounded frame outputs.
- App-only HIL opt2 replay completed a 555-frame lying diagnostic prefix with 0 mismatches or gaps, minimum 5,740 B stack and 61,100 B heap. The board's worst frame 550 took 1,862.481 ms (rank 360.459 ms, breath 941.178 ms, cardiac 545.159 ms); prefix p99 was 141.859 ms. Worst isolated spatial time was about 135 ms. This prefix deliberately exits 1 and does not establish whole-sample parity.
- Next iteration applies equivalent beam covariance over 20 unique lags, FFT zero-padding pruning, scalar VMD gains, float32 filtering, and lazy exact phase ranking using upper bounds. Host strict still passes. The normal UART buffer is increased within its allocation budget and frame discontinuities are announced instead of reset silently. Full COM3 replay pending.
- Opt3 on COM3 completed all 1,800 forward lying frames with zero mismatches, 811/951 HR/RR availability, no drops, 1,341.043 ms max / 1,148.563 ms p99, 5,804 B stack and 67,308 B minimum heap. The 988.743 ms breath stage was dominant at frame 570. Host-only diagnostic VMD caps of 80/128/200/300 iterations produced respectively 591/510/510/231 HR and 550/540/540/81 RR mismatches. None were retained.
- Current candidate adds direction-major cache-friendly beam reuse and a compact input queue. Arduino drains the receiver and does spatial work while an ordered worker on the other core evaluates the exact spectrum; BM1 still has the original capture frame number. HRP2 format and installed centered profile remain unchanged. The HIL runner now offers true 10 Hz independently of result delivery, checks every raw payload CRC and reports foreground and end-to-end latency separately without relaxing the 80 ms assertion.
- The initial dynamic DSP queue failed to start on hardware (reported `PIPELINE_RESOURCE_ERROR`) and the subsequent mixed static/dynamic allocation did not answer the HIL handshake. The next candidate reserves the 16 tickets, RTOS queue metadata and 11 KiB DSP stack statically, with USB initialized before profile allocation. Tests for the compact-vitals boundary include all the ceiling fixtures and the independent 1,785-frame gap/wrap replay.
- The static queue and 21 smaller history-bank allocations booted on COM3. The HIL test uses envelope CRCs and 512-byte USB writes, independent of BM1 acknowledgments. The first host pause implementation drifted to 229 ms per frame on Windows and was stopped. Clock-based sub-millisecond USB pauses restored the 100 ms schedule. The 40-frame centered probe and the full 220-frame forward empty case matched exactly, with no packet retries or gaps. Full paced test and normal-image restoration are next.
- The normal image and SHA-256 are staged under `releases/medicalradar-com3-refactor-2/`. PlatformIO reports 124,060 B static RAM and 488,625 B Flash. All required offline verifiers and the gap/wrap replay exit 0.
- Full paced COM3 HIL finished. All four samples have 0/0/0/0 differences and no gaps, overflows, queue drops or history overruns. `lying_forward` has 1,800 frames at a 100.006 ms average input interval, with 34.579 ms max foreground, 1,259.938 ms max / 1,128.695 ms p99 result latency, 5,092 B minimum stack, 42,744 B minimum internal heap and 13/16 tickets used at peak. The HIL verifier exits 1 solely on the strict 80 ms latency gate. Per-case results are in [CHG-0002](CHG-0002.md), local raw timing in `build/hil-final-times.json`. Final normal app-only write and live radar smoke are in progress.
- Final normal app-only write completed in 48.5 s with hash verification. `HRS_GUI2 state=READY radar=RUN` and 120 continuous CRC-valid BM1 at 10 Hz for 12 s were verified, then COM3 was closed. The centered calibration slot remained untouched. App SHA-256 `c1a065603806df7b81aadb6657281925adb33b553aa10128845873f3834a1aeb`. Next work is a spectral acceleration that preserves exact outputs, plus a separate occupied-person normal-mode/fall test. No comparison or reference was relaxed.
