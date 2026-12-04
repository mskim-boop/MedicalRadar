# MedicalRadar COM3 release

2026-12-04 · **medicalradar-com3-refactor-3** · Full paced COM3 comparison passed with independent scene latency

- [Build configuration](firmware/platformio.ini), [ESP32 entry point](firmware/src/main.cpp), and [shared measurement core](firmware/gui_parity). The verified firmware source is recorded in commit `fa65a47`.
- [Normal COM3 firmware.bin](releases/medicalradar-com3-refactor-3/firmware.bin) and [SHA256SUMS](releases/medicalradar-com3-refactor-3/SHA256SUMS). The image is 499,680 B, leaving 1,466,400 B in its app partition. SHA-256 is `75e88beb2a4214ac70761d82527c0fd41198857b9d534e1fc04bee2b104541b0`.
- Build with `python -m platformio run --project-dir firmware`. PlatformIO reports 499,313 / 1,966,080 B Flash (25.4%) and 120,460 / 327,680 B static DRAM (36.8%). The default environment builds the normal app, not the HIL app.
- Strict offline and paced COM3 tests have zero GUI mismatches for all four outputs across 2,780 ceiling frames. No drops, gaps or overruns on COM3. On the 1,800 lying frames, immediate presence/fall peaked at 34.822 ms and delayed vitals peaked at 955.678 ms (p99 830.706 ms). The minimum stack and internal heap were 5,052 and 13,132 B. See the [evidence report](reports/CHG-0003.md).
- In one boot, five consecutive 10 Hz lying replays matched all 9,000 frames with no gaps or drops. Peak queue depth was 10/20, maximum scene result latency was 34.940 ms, and maximum vital result latency was 959.675 ms. The latter is below 1 s but not near 80 ms. The 80 ms scene gate passed.
- COM3 now runs this normal firmware and the unchanged centered profile. `READY radar=RUN wire=2` and 610 continuous live radar rows over 61.026 seconds were verified before closing COM3. A longer live occupied test is still pending.
- A site-specific HRP2 calibration is required. For CH9102 flashes always use `--no-stub` with a hard timeout. For an app-only flash write `0x10000` only, and leave the bootloader, partition table, NVS and the correct installed profile alone. See [handoff](AGENT_HANDOFF.md) for exact app and HIL commands.

Set `$record` to the completed site empty-room recording. The first command is offline. Use the other commands only when COM3 is available.

```powershell
python -B server/provision_profile.py --port COM3 --dry-run "$record" "build/site-calibration.hrp2"
python -B server/provision_profile.py --port COM3 "$record" "build/site-calibration.hrp2"
python -B server/server_empty_monitor.py --port COM3
# Alternatively, run only the dashboard if a live view is needed.
python -B server/dashboard.py --port COM3
```

The monitor streams one joined JSONL row per frame only if HRS_GUI2 reports `READY`. `BP2` provides immediate scene state, and `BV2` provides delayed heart/respiration under the same frame ID. The dashboard uses BP2 for the live presence and fall tiles. Diagnostics remain on stderr.

## User-labelled Bandicam validation

The [2026-12-04 handoff section](AGENT_HANDOFF.md#user-labelled-bandicam-cases--2026-12-04) links the three locally captured cases and their replay commands. The dataset is verified across 1,589 labelled frames. The full 4,658-frame replay has a known waveform-history overrun and 40 respiration differences after the labelled clips. [Validation report](reports/CHG-0006.md)
