## medicalradar-hr-compare-v1.0.0

12월 7일 Garmin 심박 비교기를 재사용했다. 화면에서 HRS 시리얼과 Garmin BLE 장치를 명시적으로 선택하고 실시간 심박·차이·비교 통계를 본다. CSV, JSON, 그래프를 저장하며 대시보드/허브와 별도로 실행한다. [CHG-0016](reports/CHG-0016.md)

2026-12-10 원격 PC에 동일 패키지를 배포하고 HRS-2026-0001(302-1) 및 Garmin HRM 200의 동시 수신과 비교 통계 갱신을 확인했다. [CHG-0017](reports/CHG-0017.md)

원격 PC 바탕화면에 시작 바로가기를 만들고 비교 화면이 열리는 것을 확인했다. [CHG-0018](reports/CHG-0018.md)

개발 PC에도 동일 포터블 비교기와 바탕화면 바로가기를 배치했다. 로컬 HRS 허브 수신을 확인했다. [CHG-0019](reports/CHG-0019.md)

## medicalradar-com6-wifi-handoff-v0.1.0

`wifiCode/`에 COM6 HRS Wi‑Fi 펌웨어와 PC I/Q 수신·표시 코드, TI 입력 복구와 검증 기록을 모았다. [CHG-0014](reports/CHG-0014.md)

# 변경 이력

| 날짜 | 버전 | 변경 |
|---|---|---|
| 2026-12-08 | `medicalradar-hub-address-1` | 모듈이 접속할 허브 주소를 원격으로 변경. 펌웨어 `C:HUB_ADDR`(120초 시험 후 확정, 못 붙으면 원래 주소로 복귀), 허브 DB `module_hub`, `GET/POST /api/hub-address`(응답 없는 주소는 거부, `force`로 무시), 옮겨 간 모듈은 `moved`. 허브 테스트 14개 통과. 실기: 허브 없는 주소 124초 뒤 복귀, 두 번째 허브로 이동 후 되돌림. 운영 허브를 원격 PC 192.168.0.10으로 이전(독립 패키지 `MedicalRadarHub`, 임베디드 Python 3.14.5·numpy·scipy·pyserial, 자동 실행), HRS-2026-0001을 이 기능으로 옮김. |
| 2026-12-08 | `medicalradar-module-wifi-1` | 모듈별 Wi‑Fi. 펌웨어가 Wi‑Fi를 최대 3개 순서대로 기억하고 안 되면 다음으로 넘어감(1개면 재접속; 이전 펌웨어는 끊기면 다시 붙지 않았음). 허브 DB `module_wifi`에 모듈별 목록 저장, 접속 시 비교해 `C:WIFI_NETS`로 전송, 모듈은 120초 시험 후 확정 또는 이전 목록으로 복귀, 실패 목록은 재전송 안 함. `GET/POST /api/wifi`(암호는 돌려주지 않음), `/api/devices`에 신호 세기, 30초마다 `C:WIFI_STATUS`. NVS가 차 있으면 Wi‑Fi 드라이버 사본(`nvs.net80211`)만 지우고 재시도. 주변 Wi‑Fi 검색 `POST /api/wifi/scan`(`C:WIFI_SCAN`, 검색 중 허브가 연결을 끊지 않음, EUC‑KR SSID). 허브 테스트 13개, 대시보드 테스트 60개 통과. 실기(HRS-2026-0001): 예비 Wi‑Fi 전환 25초 확정, 없는 Wi‑Fi만 주면 145초 뒤 복귀, 검색 4회 연속 4.5~4.8초·16개. 원격 PC(192.168.0.10) 대시보드 교체. 현장 네트워크 안내서 추가. |
| 2026-12-08 | `medicalradar-remote-dashboard-1` | 다른 PC의 대시보드 지원. 허브 `--api-bind`/`--api-allow`로 허용한 IP만 API 사용(그 외 403, 목록 없이 외부 공개는 시작 거부). `POST /api/firmware`로 펌웨어 파일을 허브 PC에 올려 두고 그 경로로 업데이트하므로, 대시보드 PC의 파일로 병원 전체 업데이트 가능. 전체 업데이트가 모듈마다 파일을 다시 읽어 그 사이 바뀐 파일을 쓸 수 있던 문제 수정(처음 검사한 내용 사용). 허브 테스트 12개, 대시보드 테스트 50개 통과. 실기: 허브를 192.168.0.10 허용으로 재시작, 허용 안 된 주소 거부 확인. |
| 2026-12-08 | `medicalradar-hub-learn-rollout-1` | 대시보드에서 빈방 학습(`server/hub_learn.py`, `/api/learn`): Wi‑Fi 원신호 180프레임(준비 8초+빈방 10초)을 받아 GUI 방식으로 학습하고, 같은 침대에 새 프로필의 새 설치 기록을 만들어 바로 적용한다. 프레임 누락·CRC 오류·연결 끊김이면 실패하고 기존 프로필 유지. 병원 전체 펌웨어 업데이트(`server/hub_rollout.py`, `/api/ota/all`): 등록된 모든 모듈을 한 대씩 업데이트하고, 끊김·미지원·작업 중 모듈은 건너뛰며, 실패·복귀가 나오면 남은 모듈을 건드리지 않고 멈춘다. 대시보드 POST 본문이 chunked로 가서 허브가 빈 요청으로 받던 문제 수정(Content-Length). DB 변환 백업 연결을 닫도록 수정. 실기: 302-1 천장 290 cm 빈방 학습 2회 180프레임 무누락. 허브 테스트 10개, 대시보드 테스트 50개 통과. |
| 2026-12-08 | `medicalradar-hub-beds-1` | 침대(`beds`), 설치 이력(`installations`: 높이·기울기·거리·설치 방식·위치·설치자·메모·프로필), 빈방학습 프로필(`profiles`, HRP2 파일 자체)을 DB로 관리한다. 측정값은 시리얼로 쌓고 침대 이력은 설치 기간으로 이어 붙여 모듈 교체 후에도 연속된다. 엔진 프로필은 설치 프로필(DB) → `profiles/<시리얼>.hrp2` → 기본값 순. API `/api/beds`, `/api/install`, `/api/uninstall`, `/api/installations`, `/api/history?label=`(설치 기간 기준). 첫 DB 구조는 시작 시 백업 후 자동 변환(실제 DB 11:06 변환, 302-1 설치 1건·프로필 1건). 대시보드 등록 창에 설치 정보 입력. 허브 테스트 7개, 대시보드 테스트 22개 통과. |
| 2026-12-08 | `medicalradar-com3-wifi-ota-1` | COM3 무선 펌웨어 업데이트(A/B). 허브가 기존 TLS-PSK 세션으로 1 KiB씩 보내고(`server/hub_ota.py`, `POST /api/ota`), 모듈은 쉬는 슬롯에 쓰고 SHA-256과 이미지를 확인한 뒤 시험 부팅한다. 새 이미지는 허브 재접속·명령 수신·레이더 50프레임 전송 후에만 확정하고, 120초 안에 못 하면 이전 슬롯으로 스스로 돌아간다. `HRS_OTA_V1` 표식 없는 이미지는 허브가 거부한다. USB 처리 앱은 모듈에 남기지 않는다(`C:BOOT_USB_MODE`는 케이블 설치 안내). 허브 TLS 읽기/쓰기 직렬화, API 403 응답 전 본문 읽기 수정. 실측: 907 KB 52초 전송·확정, 확정 안 하는 시험 이미지는 120초 뒤 app0으로 자동 복귀. |
| 2026-12-07 | `medicalradar-com3-wifi-1` | COM3 무선 모드 추가. app1(0x1f0000) 브리지가 TI 프레임을 TLS-PSK(`hrs-com3-v1`, 192.168.0.4:55011)로 보내고, PC `server/wifi_gateway.py`가 같은 C++ 엔진(`firmware/gui_parity/live.cpp`)으로 계산해 USB와 같은 R8BR(wire 7)을 `socket://127.0.0.1:55012`로 제공한다. `C:BOOT_WIFI_MODE`/`C:BOOT_USB_MODE`, 낙상 상태 NVS 미러. 엔진은 Bandicam 3구간 1,589프레임에서 replay와 차이 0, 실측 60초 600프레임 누락 0. Garmin BLE 심박 정확도 비교·저장 GUI(`server/hr_compare.py`). |
| 2026-12-07 | `medicalradar-com3-refactor-11` | 모듈 시리얼(NVS, `SET_SERIAL`)과 시각 동기(`SET_TIME`), 1초 요약 줄 SUM1(날짜,시간,시리얼,재실,심박,호흡,낙상의심/정상)과 일별 CSV, 대시보드 시리얼 기록을 추가했다. wire v7. 알고리즘 변경 없음. COM3 130초 실측 누락 0. [CHG-0015](reports/CHG-0015.md) |
| 2026-12-07 | `medicalradar-com3-refactor-10` | COM3 설치값 편집과 GUI 방식 빈방 학습, 원시 캡처 보관, HRP2 백업·적용·복원 패널을 추가했다. 기존 HRP2 바이트 일치, HIL 4,658프레임 일치, 실제 빈방 180프레임 무누락 및 적용·복원을 확인했다. [CHG-0013](reports/CHG-0013.md) |
| 2026-12-07 | `medicalradar-com3-refactor-9` | 재실 첫 True 또는 바닥 변동폭 0.25 dB 미만 2초로 해제한다. 보호자 `FALL_ACK`와 wire v6를 추가했다. COM3 복원 경보 12:18:19.458 자동 해제, HIL 4,658프레임 일치, 일반 61.136초 무누락. [CHG-0012](reports/CHG-0012.md) |
| 2026-12-07 | `medicalradar-com3-refactor-8` | 총전력 단독 해제를 제거하고 기립·공간 공실 확인 및 wire v5 진단을 추가했다. 무동작 기록 재생에서 퇴실 후 12.765초에 해제. COM3 HIL 4,658프레임 일치, 일반 앱 61.005초 무누락. [CHG-0011](reports/CHG-0011.md) |
| 2026-12-07 | `medicalradar-com3-refactor-7` | 공실 드리프트를 재보정하고 10초 확인을 적용했다. wire v4에 원신호·5초 변동폭을 추가했다. HIL 4,658프레임 차이 0, 실제 공실 11:09:12.253에 낙상 해제, 일반 모드 61.085초 무누락. [CHG-0010](reports/CHG-0010.md) |
| 2026-12-07 | `medicalradar-com3-refactor-6` | GUI 낙상 이벤트를 유지하며 BP2 wire v3에 지속 상태와 해제 사유를 추가했다. Bandicam 낙상 3266→3406, 클립 끝에도 래치 유지. 4,658프레임 HIL 출력 불일치·UART 손실 0, 일반 앱 61.007초 무누락. [CHG-0009](reports/CHG-0009.md) |
| 2026-12-04 | `medicalradar-com3-refactor-5` | UART를 고우선순위 수신 태스크와 전용 링으로 분리하고 FIFO 여유를 늘렸다. ACK 없는 실기 4,658프레임(재실 2,070) 차이·UART 초과·누락 0. 일반 앱 설치 후 실제 센서 61.003초 무누락. [CHG-0008](reports/CHG-0008.md) |
| 2026-12-04 | `medicalradar-com3-refactor-4` | 생체 파형 이력의 만료 블록을 먼저 반환하고 무손실 인코딩을 개선했다. Bandicam 4,658프레임 재실·낙상·심박·호흡 오프라인 차이 0, 이력 77,133/81,920 B. 천장 2.9 m 현장 HRP2와 새 일반 앱을 패키징했다. [CHG-0007](reports/CHG-0007.md) |
| 2026-12-04 | 인수인계 시험 데이터 | 사용자가 지정한 공실·재실·낙상 영상과 I/Q 1,589프레임을 시각 기준으로 매칭했다. 세 구간의 C++ 출력 네 항목이 GUI 저장값과 일치했다. 전체 재생은 파형 이력 초과와 호흡 차이 40프레임을 확인했다. [CHG-0006](reports/CHG-0006.md) |
| 2026-12-04 | 인수인계 | 실제 낙상 여부가 확인되지 않은 천장 경보 기록을 인수인계 및 검증 샘플에서 제외했다. [CHG-0005](reports/CHG-0005.md) |
| 2026-12-04 | `medicalradar-com3-refactor-3` | `BP2` 재실·낙상과 지연 가능한 `BV2` 생체 결과를 분리했다. 실기 2,780프레임과 누운 샘플 5회 9,000프레임 모두 일치, 누락 0. 스트레스 최대 재실·낙상 34.940ms, 생체 결과 959.675ms, 큐 10/20. 일반 앱 복원 후 실제 레이더 61초 확인. [CHG-0003](reports/CHG-0003.md) |
| 2026-12-04 | `medicalradar-com3-refactor-2` | COM3 10Hz 재생 2,780프레임 일치, 누락 0. 입력과 생체 평가를 두 코어로 분리했다. 누운 샘플 최대 입력 처리 34.579ms, 최대 결과 지연 1,259.938ms로 80ms 기준 미달. 일반 펌웨어 복원 및 실제 레이더 10Hz 확인. [CHG-0002](reports/CHG-0002.md) |
| 2026-12-03 | `medicalradar-com3-refactor-1` | GUI 공통 C++ 코드를 COM3 앱에 연결했다. 천장 2,780프레임 차이 0, 앱 380,016 B, 런타임 DRAM 여유 20.7% 추정. 후속 작업으로 HRS_GUI2 서버 호환 및 HRP2 보정 도구를 추가했다. [CHG-0002](reports/CHG-0002.md) |
| 2026-12-03 | `gui-parity-cpp-1` | 네 값을 원신호에서 직접 계산하는 C++ 구현으로 인수인계를 교체했다. Windows GUI 대비 중복 없는 실측 22,533프레임에서 불일치 0, Xtensa 라이브러리 컴파일 완료. 당시 보고서는 `fw/gui-parity-cpp-1` 태그에 보존. |
| 2026-12-03 | `medicalradar-com3-preview-1` | COM3 후보 소스·서버 CLI와 실제 원신호 5건을 MedicalRadar에 정리했다. Windows 기준과 펌웨어 재생기를 독립 실행해 누운 구간의 미출력과 오경보를 재현했다. [CHG-0001](reports/CHG-0001.md) |
