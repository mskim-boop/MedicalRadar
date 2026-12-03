# COM3 펌웨어 검증 후보

2026-12-03 · `medicalradar-com3-preview-1` · 로컬 Git 태그 `fw/medicalradar-com3-preview-1`

**상태는 ESP32 이미지 빌드 및 오프라인 재생 검증 완료, GUI 동등성 실패, COM3 설치 보류다.** 서버에서 빈방 학습을 지시하고, 보드가 계산한 심박·호흡·재실·낙상 의심을 출력하는 후보를 담았다.

| 항목 | 경로 |
|---|---|
| 다음 에이전트의 시작 문서 | [AGENT_HANDOFF.md](AGENT_HANDOFF.md) |
| ESP32 C/C++ 소스와 빌드 설정 | [main.cpp](firmware/src/main.cpp), [platformio.ini](firmware/platformio.ini) |
| 서버 제어·결과 수신 | [server_empty_monitor.py](server/server_empty_monitor.py) |
| 기준이 되는 Windows v0.1.36 오프라인 판정 소스 | [bed_monitor_core.py](reference_gui/combined/bed_monitor_core.py) |
| 실제 원신호 5개와 GUI 기준 출력 | `validation/samples/`, [파일별 체크섬](validation/index.json) |
| 후보의 프레임별 재현 검증 | [verify.py](validation/verify.py), [후보 결과 지문](validation/preview_baseline.json) |
| 빌드 이미지와 SHA-256 | [firmware.bin](releases/medicalradar-com3-preview-1/firmware.bin), [SHA256SUMS](releases/medicalradar-com3-preview-1/SHA256SUMS) |
| 변경·시험 기록 | [CHG-0001](reports/CHG-0001.md) |

### 빌드와 실행

프로젝트 루트에서 `python -m platformio run --project-dir firmware`로 빌드한다. Arduino IDE나 별도 스케치는 필요하지 않다. PlatformIO가 쓰는 Arduino-ESP32 프레임워크는 직렬 포트·NVS용으로 포함된다.

`python -B validation/verify_gui.py`는 기준 GUI 코드를, `python -B validation/verify.py --require-gui-match`는 후보 C/C++를 원신호로 검증한다. 현재 동등성 검사 종료코드는 1이다. 기준 GUI 3,080프레임 재현, 천장 후보 2,780프레임 비교, 누운 샘플의 심박·호흡 미출력 및 오경보 4건을 확인했다.

서버 수신 CLI 사용법은 `python server/server_empty_monitor.py --help`로 조회한다. 실제로 해당 펌웨어가 설치된 보드에서는 `python server/server_empty_monitor.py --device <USB일련번호>`로 시작한다. 로컬 샘플 재생에는 COM 포트가 필요하지 않다.

원본 프로젝트는 `D:\codex\의료레이더\프로젝트\HRS_IQ_GUI`, 기준 소스 커밋은 `d5082f8`, 원본 태그는 `fw/arduino-server-empty-preview-1`이다. GUI 기준 코어는 실제 Windows 설치본과 SHA-256 `c2d3de2a2afb375f3ad99057478afcb7a645f404a1d59c523f7db05ff6cee512`가 같다.
