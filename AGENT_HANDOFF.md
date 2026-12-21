# MedicalRadar COM3 인수인계

2026-12-07 · **medicalradar-com3-refactor-10**

[공통 C++ 처리기](firmware/gui_parity/processor.cpp)의 `Processor::decode_spatial`과 `Processor::measure_vitals`, [COM3 UART·작업 스레드](firmware/src/main.cpp)부터 보면 된다. 센서 UART 수신은 별도의 고우선순위 태스크가 맡는다. 재실·낙상은 BP2로 즉시 전송한다. 순서가 유지되는 별도 생체 작업 스레드에서 심박·호흡을 계산해 원래 프레임 ID로 BV2를 보낸다. UART 변경은 [CHG-0008](reports/CHG-0008.md), 이력 수정은 [CHG-0007](reports/CHG-0007.md)에 있다.

Wire v6 BP2의 `fall`은 기존 GUI 이벤트, `fall_state`는 별도의 지속 상태다. 첫 재실 True 또는 원시 바닥 반사의 5초 `P90−P10 <0.25 dB`가 2초 연속이면 해제한다. NVS 복원 상태에도 같은 규칙이 적용된다. 바닥 원신호, 형상, 점 수와 기립은 진단이며 해제에 쓰지 않는다. 보호자는 안전을 직접 확인한 뒤 대시보드의 수동 확인을 누를 수 있다. [원인과 검증](reports/CHG-0012.md).

## 대시보드 설치 설정과 빈방 학습

1. 저장소 루트에서 `python -m pip install -r server/requirements.txt`로 의존성을 설치하고 `python -B server/dashboard.py --port COM3`을 실행한다. `http://127.0.0.1:8765/`의 **설치 설정 / 빈방 학습**을 연다. 다른 COM3 모니터는 닫는다.
2. 패널에 표시된 장치의 현재 설치값을 확인하고 필요하면 수정한다. 고정값은 x/y·좌우 회전·기울기 0과 하향 −90°다. **빈방 학습 후 적용**을 눌러 준비 8초 동안 감지 구역을 비우고, 다음 10초에 들어가지 않는다. 수집 완료가 표시되면 돌아와도 된다.
3. 화면에서 백업, 데이터 슬롯 기록, 재부팅 검증, 연결 회복을 확인한다. 실패하면 화면 이유와 `%USERPROFILE%\MedicalRadar_backups\learn_<timestamp>\application.json`을 먼저 확인한다. 잘못되거나 미완료된 학습은 플래시하지 않는다. **이전 HRP2 복원**으로 최근 검증된 전체 슬롯 백업을 복원하고 시리얼 모니터 연결과 CRC를 확인한다.

원시 수집은 기본으로 꺼져 있다. 동작 중 R8BR 채널 3만 추가하며 BP2/BV2는 기존 wire v6다. 앱·NVS와 COM6에는 쓰지 않는다. ESP32 ROM 전체 슬롯 읽기에는 `--no-stub read-flash --flash-size 4MB`와 180초 하드 타임아웃이 필요하다. 기본 `keep` 읽기가 이 장치에서 중단된 사례가 있으며, `4MB` 설정으로 SPI 파라미터가 초기화된 것을 확인했다. [GUI 규칙과 검증](reports/CHG-0013.md).

## 오프라인 재현

저장소 루트에서 실행한다. 이 명령들은 COM3를 열지 않는다.

```powershell
python -m platformio run --project-dir firmware -e hrs_com3
python -B validation/verify_bandicam.py --compare-cpp
python -B validation/verify_fall_state.py
python -B validation/analyze_floor_diag.py --output build/refactor8-offline
python -B validation/verify_floor_trial.py --record build/refactor8-lying-trial.jsonl --still 11:31:54 --out 11:33:16
python -B validation/verify_floor_clutter.py
python -B validation/verify_quiet_archive.py --refactor8-live 'C:/Users/JCOMS_Lab2/MedicalRadar_backups/live_refactor8_test_20261207.jsonl'
python -B validation/verify.py --require-gui-match
python -B validation/verify.py --samples-only
python -B validation/verify_gui.py
python -B validation/verify_wire_guards.py
python -B validation/verify_server_compat.py
python -B validation/verify_gui_parity_gaps.py
python -B validation/verify_installation_setup.py
python -B validation/verify_engine_update.py
```

새 연속 기록 4,658프레임과 기존 비교 대상 천장 2,780프레임의 네 출력이 모두 일치했다. `python -B validation/gui_parity.py verify`는 반올림 전 수치와 벽면 샘플도 비교한다. 과거 미리보기 기준은 `fw/medicalradar-com3-preview-1`에서 재현한다.

## 사용자 라벨 Bandicam · 2026-12-04

로컬 [자료](validation/samples/bandicam_20261204)의 각 사례에 `video.mp4`, 시각·GUI 출력표, 정렬된 TI `uart.bin`이 있다. [매니페스트](validation/bandicam_20261204.json)가 구간·프레임·SHA-256을 정의한다.

| 사례 | 영상 시작 KST | I/Q 프레임 | GUI 경보 |
| --- | --- | ---: | ---: |
| `01_empty` 공실 | 15:33:02.228 | 215 | 0 |
| `02_occupied` 재실 | 15:33:54.010 | 1,168 | 0 |
| `03_fall` 낙상 시험 | 15:35:58.921 | 206 | 1 |

낙상 시험은 사용자가 영상 구간에 붙인 라벨이다. GUI 알림은 프레임 3266, 15:36:16.152 KST(영상 시작 후 17.231초)에 나왔다. 별도의 경보 프레임 561은 라벨 구간 밖이다. GUI 재생 시 `validation/samples/bandicam_20261204/record/20261204153047_179360`을 열고 해당 시각으로 이동한다. 이 경로는 초기 공실 보정 `background_initial`과 재생 상태 복원에 필요한 연속 이력을 보존한다. 녹화와 영상은 Git에 넣지 않는다.

## 현장 HRP2 및 COM3

현장 설정은 천장 2.9 m, 하향 90°, 침대 높이 0.3 m다. 설치용 [HRP2](releases/medicalradar-com3-refactor-10/bandicam-20261204.hrp2)는 기록의 공실 초기값으로 생성했다. 다른 장소에 이 HRP2를 그대로 사용하면 안 된다. 아래 명령은 같은 기록에서 파일만 재생성하는 예이며, 연결된 장치에는 쓰지 않는다.

```powershell
$record = 'validation/samples/bandicam_20261204/record/20261204153047_179360'
python -B server/installation_setup.py --from-record $record --output 'build/bandicam-refactor10.hrp2'
```

**CH9102는 항상 esptool `--no-stub` 및 하드 타임아웃을 사용한다.** 업로드 스텁 사용 시 물리적으로 다시 연결해야 포트가 복구될 수 있다. 타임아웃이면 중단한다. 아래 명령은 앱 `0x10000`만 기록하며 부트로더·파티션 테이블·NVS·기설치 HRP2는 변경하지 않는다. 일반 앱 자체는 낙상 래치를 NVS에 보존한다. HIL에는 해당 기록의 HRP2가 먼저 설치돼 있어야 한다.

COM3 앱은 refactor-10 일반 빌드다. 배포 직후 기존 Bandicam HRP2로 61.003초 동안 BP2/BV2 611쌍을 받아 UART 초과·누락 0을 확인했다. `dram_min=8,684 B`, `largest=6,388 B`. 새 학습 CRC `5f4a81c1`의 READY/RUN과 재실·낙상 스트림을 검증한 뒤, 대시보드로 원래 CRC `1f220638`을 복원했다. 현재 원래 HRP2가 적재되어 있고 검증용 대시보드와 COM3는 닫혀 있다. [현장 검증](reports/CHG-0013.md).

```powershell
function Write-Com3App($image) {
    python -c "import subprocess,sys; subprocess.run([sys.executable,'-m','esptool','--chip','esp32','--port','COM3','--no-stub','write-flash','0x10000',sys.argv[1]],timeout=135,check=True)" $image
    if ($LASTEXITCODE -ne 0) { throw 'COM3 앱 쓰기 중단. 타임아웃 시 재시도하지 않는다.' }
}

python -B validation/verify_hil.py --prepare
python -m platformio run --project-dir firmware -e hrs_com3_hil
Write-Com3App 'firmware/.pio/build/hrs_com3_hil/firmware.bin'
python -B validation/verify_hil.py --bandicam --port COM3 --paced --free-run --report build/refactor10-hil.json --timings build/refactor10-hil-times.json
# HIL 보고서에서 아래 요구 기준을 확인한 후에만 일반 모드로 복원한다. HRP2는 그대로 둔다.
Write-Com3App 'releases/medicalradar-com3-refactor-10/firmware.bin'
python -B validation/verify_live.py --port COM3 --seconds 61
```

`--bandicam --free-run`은 프레임별 ACK나 재시도 없이 전체 기록을 10 Hz로 공급한다. 온전한 4,658프레임, GUI 차이 0, 래치 상태와 해제 사유 일치, UART 초과·누락·생체 큐 드롭 0을 확인한다. UART0으로 들어오지만 정상 앱의 UART2와 같은 FIFO 설정, 수신 태스크 및 TI 조립기를 통과한다. BP2 기준은 80 ms 미만이다. BV2 1초 벤치마크는 별도로 유지했다. refactor-10은 BP2 최대 37.559 ms, BV2 최대 1,094.027 ms여서 스크립트는 1을 반환했다.

일반 모드에서 대시보드와 JSONL 모니터 중 하나만 연다. `C:profileStatus`의 `rx_fifo`, `rx_full`, `rx_peak`, `rx_stack`은 UART FIFO 초과, 드라이버 링 포화, 소프트웨어 링 피크, 수신 스택 여유다. `dram_min`, `largest`, `history_overrun`, `queue_drop`도 확인한다. 실제 재실·낙상 반응의 추가 현장 시험은 저장 데이터 재생과 별개다.

```powershell
python -B server/dashboard.py --port COM3
# 또는 아래 명령만 실행한다.
python -B server/server_empty_monitor.py --port COM3
```

[최종 위치 및 상태](FINAL.md) · [설치 설정·빈방 학습](reports/CHG-0013.md) · [체크섬](releases/medicalradar-com3-refactor-10/SHA256SUMS)


## 2026-12-07 · refactor-11 (wire v7)
- 1초 요약 줄 `SUM1,날짜,시간,시리얼,재실,심박,호흡,낙상의심|정상`. 명령은 `SET_SERIAL HRS-YYYY-NNNN`, `serialStatus`, `SET_TIME <로컬 epoch ms>`. 대시보드에서 시리얼을 기록하고, 대장은 `MedicalRadar_backups\hrs_serial_registry.json`이다. 자세한 내용은 [CHG-0015](reports/CHG-0015.md).
