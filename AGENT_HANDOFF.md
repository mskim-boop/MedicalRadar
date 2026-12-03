# MedicalRadar 에이전트 인수인계

2026-12-03 · COM3 천장형 · `medicalradar-com3-preview-1`

**다음 작업은 누워 있는 사람을 빈 침대로 판정하는 첫 프레임을 찾아 Windows 판정과 맞추는 것이다.** 180초 연속 재실 샘플에서 펌웨어 후보는 GUI와 1,706/1,800프레임의 재실 상태가 달랐다. 심박·호흡이 한 번도 나오지 않았고 낙상 오경보가 4번 있었다. COM3에는 이 후보를 설치하지 않았다.

## 다음 에이전트가 바로 실행할 명령

이 PC의 PowerShell에서 실행한다. 세 검증 모두 USB나 실행 중인 병상 모니터를 사용하지 않는다.

```powershell
Set-Location 'C:\Users\JCOMS_Lab2\orca\projects\MedicalRadar'
git status --short --branch
python -B validation/verify.py --samples-only
python -B validation/verify_gui.py
python -B validation/verify.py --check-preview
python -B validation/verify.py --require-gui-match
```

| 명령 | 인수 시 기대 결과 | 용도 |
|---|---|---|
| `--samples-only` | 종료 0, 5건 3,080프레임 | 파일별 SHA-256과 원신호·CSV 프레임 연결 검사 |
| `verify_gui.py` | 종료 0, 5건 모두 일치 | 포함된 Windows 기준 코드로 원신호에서 네 값을 다시 계산 |
| `--check-preview` | 종료 0, 천장형 4건 | 리팩토링 전 후보와 프레임별 출력이 같은지 확인 |
| `--require-gui-match` | **현재 종료 1** | 천장형 4건에서 GUI와 다른 필드나 프레임이 하나라도 있으면 실패 |

구현을 의도적으로 고치면 `--check-preview`는 달라질 수 있다. 새 결과는 기존 기준 파일을 덮어쓰기 전에 `--require-gui-match`의 항목별 차이와 함께 변경 보고서에 남긴다. `preview_baseline.json`은 과거 후보의 지문이고 `samples/*/reference.csv`가 GUI 비교 기준이다.

검증 PC는 Windows x64, Python 3.14.5, GNU g++ 13 계열, PlatformIO Core 6.2.0을 사용했다. 기본 C++ 검증은 Python 표준 라이브러리와 g++만 사용한다. `CXX`로 컴파일러 실행 파일을 지정할 수 있다. GUI 기준 재생에 쓰는 패키지는 `python -m pip install -r validation/requirements-gui.txt`로 설치한다. ESP32 이미지 빌드는 다음과 같다.

```powershell
python -m pip install platformio==6.2.0
python -m platformio run --project-dir firmware
```

새 Orca 워크트리에서도 실측 파일을 다시 복사할 필요가 없다. 그 워크트리에서 아래 환경변수를 설정하고 동일한 검증 명령을 실행한다. 원신호·학습 기준·프레임별 생체값은 이 PC의 지정 폴더에만 보관한다.

```powershell
$env:MEDICALRADAR_SAMPLES = 'C:\Users\JCOMS_Lab2\orca\projects\MedicalRadar\validation\samples'
```

## 원신호 샘플과 정답의 의미

원천은 `D:\HRS\통합모니터\captures\monitor\2026`이다. 각 기록의 **첫 완전한 프레임부터** 10 Hz 흐름을 연속으로 잘랐다. 아래 5개 구간에서 건너뛴 프레임 번호는 0개다. 매 폴더의 `uart.bin`에는 점군과 전체 I/Q가 들어 있고, `background_initial`에는 그 기록의 GUI 시작 기준이 있다. `metadata.json`에는 설치·레이더 설정, `reference.csv`에는 프레임 번호, 샘플 상대초, 실제 수집 경과초, GUI 재실·심박·호흡·낙상 이벤트가 있다. CSV 공란은 그 시점에 값을 출력하지 않았다는 뜻이다.

| 샘플 | 원본 폴더 이름 | 프레임 / 구간 길이 | 현장 상황과 쓰임 |
|---|---|---:|---|
| `empty_forward` | `20261203140433_075459` | 220 / 21.900초 | 빈 침대. 전방 구역 학습 입력 |
| `empty_centered` | `20261203151210_471524` | 520 / 51.902초 | 빈 침대. 중앙 구역 학습 입력 |
| `lying_forward` | `20261203134937_820026` | 1,800 / 179.910초 | 처음부터 끝까지 누워 있음. 60초 이후 출력과 오경보 검증 |
| `standing_left` | `20261203154204_323739` | 240 / 23.892초 | 침대 왼쪽 옆에 약 5초 서 있던 시험. 정확한 기립 시작·종료 프레임은 미표기 |
| `fall_left_wall` | `20261125154252_714757` | 300 / 29.900초 | 수집 약 5초부터 왼쪽 바닥 낙상. 벽 설치에서 GUI가 14.309초에 경보 1건 |

천장 설치는 2.9 m, 수직 하향, 침대 0.3 m다. Y구역이 전방 0~1.9 m와 중앙 −0.8~0.8 m로 달라 재생기도 해당 구역별로 빌드한다. **배포용 후보 이미지의 기본값은 중앙 구역**이다. 벽 기록은 1.3 m, 하향 60°라 천장 후보와 비교하지 않는다. 이 묶음에는 실제 천장 낙상 양성 시험이 없다. 두 빈방 샘플은 각 후보의 학습에도 쓰였으므로 독립적인 공실 성능을 계산할 수 없다.

GUI는 기록 당시의 설치 기준을 읽고, 펌웨어 후보는 같은 설치의 빈방 샘플로 별도 학습한 NVS 기준을 읽는다. 원신호는 같지만 기준 생성 방식까지 일치시키지는 않았다. 수치가 달라지는 원인을 찾을 때 학습 차이도 함께 조사한다. 메타데이터와 펌웨어 헤더에 적힌 레이더 프로필 해시도 서로 다르므로 동일한 현장 설정이라고 가정하지 않는다.

## 이번 재생에서 나온 값

아래 숫자는 샘플의 **불일치 프레임 수**다. 미확정·공실·재실은 각각 구분했고, 심박·호흡은 미출력 여부와 0.1 단위의 값을 모두 비교했다. 낙상은 알람 발생 프레임 단위로 비교했다.

| 샘플 | 심박 | 호흡 | 재실 | 낙상 |
|---|---:|---:|---:|---:|
| `empty_forward` | 0 | 0 | 160 | 0 |
| `empty_centered` | 0 | 0 | 334 | 0 |
| `lying_forward` | 811 | 951 | 1,706 | 4 |
| `standing_left` | 0 | 0 | 170 | 0 |

`lying_forward`에서 GUI의 첫 재실은 수집 경과 **13.365초**, 첫 호흡은 **73.372초**, 첫 심박은 **79.367초**다. 후보에서 두 생체값은 모두 공란이다. GUI 낙상은 0건이고 후보의 오경보는 **47.369, 119.870, 143.874, 166.376초**다. 디버깅할 때 `reference.csv`의 `capture_elapsed_s`로 찾는다. `sample_s`는 첫 패킷을 0초로 잡아서 위 시간과 약 2.468초 차이가 난다.

## 코드에서 볼 곳과 작업 순서

1. **재실을 먼저 맞춘다.** `reference_gui/combined/bed_monitor_core.py`의 `CeilingBedEcho`, `BedMonitorEngine`과 `firmware/src/patient_core.c`의 `pm_step`, `firmware/src/server_empty.h`의 `ServerEmpty::measure`를 비교한다. 첫 재실 전후의 침대 안 거리 후보, I/Q 움직임, 상태 전환을 동일한 프레임 번호로 대조한다. 빈 침대 두 건과 왼쪽 기립도 함께 재생해, 재실 유지 시간을 늘려 생긴 오판을 확인한다.
2. **재실이 일치한 구간에서 생체값을 비교한다.** GUI 쪽은 `bed_vitals.py`, `waveform_vitals.py`, `minute_average.py`다. 펌웨어는 `pm_step`과 `ServerEmpty::average`다. 재실 진입 때부터 후보를 모으고 60초 연속 재실 후 최근 1분 평균을 1초마다 갱신하는 흐름을 유지한다. 원 추정값이 사라졌는지, 재실 초기화 때문에 평균이 비었는지 따로 센다. GUI의 12개 가상채널 후보 선택과 후보의 4채널 생체 처리 차이가 남아 있다.
3. **낙상은 시각까지 비교한다.** GUI `raw_floor_power.py`와 후보 `empty_power_fall.c`, `bed_fall.cpp`의 기립 확인을 본다. 공실 시 원본 바닥 반사파워의 5초 변화와 1~2 m 기립 증거를 프레임별로 대조한다. 왼쪽 기립·연속 재실의 오경보와 실제 낙상 누락을 별도로 기록한다. 천장 설치에서 시각이 확인된 낙상 기록을 확보하면 독립 샘플로 추가한다.
4. **메모리 절약 전후에 같은 샘플을 돌린다.** 기존 구조를 바꾸기 전 `--check-preview`로 시작점을 확인하고, 변경 후 `--require-gui-match`의 네 항목과 빌드 크기를 기록한다. 호스트 재생은 실제 펌웨어의 판정 소스를 사용하고 NVS만 메모리로 모사한다. ESP32 실기 힙 여유, UART 부하, 재부팅 후 영속성은 별도 실기 검증 항목이다.
5. **마무리 기록.** 변경한 함수, 샘플별 전후 수치, 아직 재현되지 않은 조건, 빌드 결과를 다음 `reports/CHG-NNNN.md`에 남기고 `CHANGELOG.md`와 `FINAL.md`를 갱신한다. 사용자가 정한 범위는 COM3 단독, GUI 불일치 후보 설치 보류다. 이번 작업은 오프라인 리팩토링·검증이다.

## 서버와 빈방 학습 계약

`server/server_empty_monitor.py`는 해당 펌웨어의 `BM1` 메시지에서 CRC를 검증해 심박, 호흡, 재실, 낙상 의심을 JSONL로 출력한다. `-1`은 `null`로 표출한다. 낙상 값은 그 프레임에서 발생한 이벤트다. `status`는 조회, `empty <32자리 소문자 16진 요청 ID>`는 빈방 학습 지시다. 요청 후 정상 입력 80프레임을 기다리고 100프레임 동안 학습한다. 완료 기준은 NVS에 저장한다. 서버는 심박·호흡을 재연산하지 않는다.

소스와 이미지 버전은 [FINAL.md](FINAL.md), 검증 명령의 실행 결과와 복원 방법은 [CHG-0001](reports/CHG-0001.md), 샘플별 파일 체크섬은 [index.json](validation/index.json)에 있다.
