# MedicalRadar COM3 handoff

2026-12-04 · **medicalradar-com3-refactor-3**

Start with `Processor::decode_spatial` and `Processor::measure_vitals` in [processor.cpp](firmware/gui_parity/processor.cpp) and the [COM3 UART and workers](firmware/src/main.cpp). The foreground emits presence/fall (BP2) immediately and passes compact frame tickets to the ordered vitals worker. Its helper handles independent spectral candidates only. Delayed rates (BV2) keep the original frame ID. The [change report](reports/CHG-0003.md) and [progress log](reports/CHG-0003-progress.md) contain the wire format, timing and memory evidence.

## Offline reproduction

Run from the repository root. These commands do not use a serial port.

```powershell
python -m platformio run --project-dir firmware
python -B validation/verify.py --require-gui-match
python -B validation/verify.py --samples-only
python -B validation/verify_gui.py
python -B validation/verify_wire_guards.py
python -B validation/verify_server_compat.py
python -B validation/verify_gui_parity_gaps.py
```

Strict replay is zero mismatches in all four fields on all 2,780 ceiling frames. `python -B validation/gui_parity.py verify` additionally checks the unrounded rates and the wall sample. The historic preview baseline should be reproduced from `fw/medicalradar-com3-preview-1`, not this worktree.

## User-labelled Bandicam cases · 2026-12-04

Local data is in [validation/samples/bandicam_20261204](validation/samples/bandicam_20261204). Each numbered case has the original clip as `video.mp4`, aligned TI packets as `uart.bin`, and their capture timestamps and saved GUI features. The [manifest](validation/bandicam_20261204.json) defines the video intervals, frame IDs, user labels and SHA-256 hashes.

| Case | Video start (KST) | I/Q frames | Saved GUI alerts |
| --- | --- | ---: | ---: |
| `01_empty` | 15:33:02.228 | 215 | 0 |
| `02_occupied` | 15:33:54.010 | 1,168 | 0 |
| `03_fall` | 15:35:58.921 | 206 | 1 |

The fall is a user label for the video scenario. The saved GUI alert was at 15:36:16.152 KST, 17.231 s into the clip, on frame 3266. An earlier GUI alert on frame 561 is outside the labelled intervals. The ceiling installation is 2.9 m high, with a vertical downward view and a 0.3 m bed.

```powershell
python -B validation/verify_bandicam.py
python -B validation/verify_bandicam.py --compare-cpp
```

The first command checks file hashes, TI I/Q and frame alignment. The second builds the host C++ replay and uses the saved empty-room baseline and full continuous recording to preserve state before each clip. All four outputs agreed with the saved Windows GUI values on all 1,589 labelled frames. The full 4,658-frame replay exited 1 after one waveform-history overrun, with 40 respiration mismatches after the last video window. Use the [change report](reports/CHG-0006.md) for the full-session limitation.

For GUI playback, open `validation/samples/bandicam_20261204/record/20261204153047_179360` and seek to the case's start time. The `record` directory retains the continuous frame history and `background_initial`. Raw recordings and videos are stored locally under the ignored samples directory.

## Site provisioning and hardware checks

Set `$record` to the directory of a completed GUI empty-room recording for the site. Install the dependencies with `python -m pip install -r server/requirements.txt -r validation/requirements-gui.txt`. The first command below only builds the local profile and prints the esptool command. Close other programs using COM3 before the actual profile write or monitor.

```powershell
python -B server/provision_profile.py --port COM3 --dry-run "$record" "build/site-calibration.hrp2"
python -B server/provision_profile.py --port COM3 "$record" "build/site-calibration.hrp2"
python -B server/server_empty_monitor.py --port COM3
# Alternatively, run the dashboard instead of the monitor above.
python -B server/dashboard.py --port COM3
```

The helper derives the address and size from the COM3 partition CSV, currently `0x3d0000` and 192 KiB. It writes only this profile slot, separate from the firmware image, and can reuse a dry-run file if its contents are identical.

The monitor queries `C:profileStatus` and exits unless HRS_GUI2 is `READY`. Stdout keeps one JSONL row per frame. The original fields remain and the v2 monitor adds latency, queue depth and result availability. The dashboard receives the raw BP2 scene separately, so it updates before BV2. Firmware notes and warnings about lost or missing records go to stderr. Type `status` to query again. The old `empty` command only explains offline provisioning and sends nothing to the device.

During an authorized board test, check boot, profile `READY`, sustained 10 Hz, peak latency, minimum heap, stack high-water and real ceiling-fall sensitivity. `C:profileStatus` exposes `dram_min`, `largest`, `stack_free`, `max_us`, `history_peak`, `history_overrun`, `overflow` and `bt_release`. Do not infer hardware or clinical validation from sample parity.

[Final location and image](FINAL.md) · [Image checksum](releases/medicalradar-com3-refactor-3/SHA256SUMS)

## COM3 HIL and app-only writes

**Always use `--no-stub` on this CH9102 adapter.** The upload stub can hang and require replugging. Enforce a hard subprocess timeout and stop on a timeout. Do not write the bootloader, partition table or NVS.

```powershell
function Write-Com3App($image) {
    python -c "import subprocess,sys; subprocess.run([sys.executable,'-m','esptool','--chip','esp32','--port','COM3','--no-stub','write-flash','0x10000',sys.argv[1]],timeout=135,check=True)" $image
    if ($LASTEXITCODE -ne 0) { throw 'COM3 app write stopped. Do not retry a timeout.' }
}

python -B validation/verify_hil.py --prepare
python -m platformio run --project-dir firmware -e hrs_com3_hil
Write-Com3App 'firmware/.pio/build/hrs_com3_hil/firmware.bin'
New-Item -ItemType Directory -Force build | Out-Null
python -B validation/verify_hil.py --port COM3 --paced --report build/hil-v3d.json --timings build/hil-v3d-times.json
python -B validation/verify_hil.py --port COM3 --paced --case lying_forward --repeat 5 --report build/hil-v3-stress.json --timings build/hil-v3-stress-times.json

# Run separately after reviewing HIL, to leave the device in normal radar mode.
Write-Com3App 'releases/medicalradar-com3-refactor-3/firmware.bin'
python -B server/server_empty_monitor.py --port COM3
```

The centered HRP2 already in the data slot is used for centered cases. Do not rewrite it if the format and site have not changed. Forward cases use a separate calibration embedded only in the HIL image. UART capture acknowledgments validate the input CRC before queuing and do not wait for vital results. Board scene, DSP and vital publication latency are reported separately. The scene limit is 80 ms and the HIL vital benchmark ceiling defaults to 1,000 ms. In normal mode `profileStatus` also reports `front_us`, `queue_depth`, `queue_peak`, `queue_capacity`, `queue_drop`, `worker_stack`, `helper_stack` and `gaps`. A live occupied or fall test remains separate from replay.

Both board HIL commands above exited 0. The full comparable suite has 2,780 matching frames. The same-boot stress has 9,000 matching frames, no gaps/drops/overruns and a 10/20 queue high-water. Worst stress publication times were 34.940 ms for scene and 959.675 ms for vitals. The 80 ms goal is met for scene, not for vitals. Details and stage measurements are in [CHG-0003](reports/CHG-0003.md).

COM3 is already flashed with the normal v3 app and the centered HRP2 is unchanged. The physical radar streamed 610 joined frames without gaps over 61.026 s and the verification process closed COM3. Run `python -B server/dashboard.py --port COM3` for the planned occupied test. Do not open the JSONL monitor and dashboard concurrently on the same port.
