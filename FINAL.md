# HRS × Garmin 심박 비교 GUI

- 버전 및 소스 기준 태그 **medicalradar-hr-compare-v1.0.0**. [수집·비교 서비스](server/hr_compare.py), [브라우저 화면](server/hr_compare.html), [Windows 패키징](server/build_hr_compare.ps1), [변경·검증 보고서](reports/CHG-0016.md).
- 상태 — 개발 PC 패키지 및 원격 설치·실제 동시 수신 검증 완료. `DESKTOP-FI1D073`의 `C:\JCOMS\HRS-Garmin-Compare\Start-Compare.cmd`로 배포·실행했다. HRS-2026-0001(302-1)과 Garmin HRM 200의 동시 BPM, 그래프와 비교 통계 6쌍 이상을 확인했다. [원격 배포 보고서](reports/CHG-0017.md)
- 배포한 원격 PC에서는 바탕화면 **HRS × Garmin 심박 비교** 바로가기를 실행한다. [바로가기 확인 기록](reports/CHG-0018.md) 새 PC에는 릴리스 ZIP 전체를 풀고 **Start-Compare.cmd**를 실행한다. 브라우저가 자동으로 열리지 않으면 해당 PC에서 http://127.0.0.1:8766/ 을 연다. 기존 대시보드와 허브는 계속 실행한다.
- 개발 PC에도 같은 버전을 `C:\JCOMS\HRS-Garmin-Compare`에 설치하고 바탕화면에 같은 이름의 바로가기를 만들었다. 개발 PC의 로컬 HRS 허브 연결은 확인했으나, Bluetooth 어댑터 오류(코드 43)로 Garmin 수신은 미확인이다. [개발 PC 설치 기록](reports/CHG-0019.md)
- 소스 실행은 저장소 루트에서 `python -m pip install bleak==3.0.2` 후 `python -B server/hr_compare.py --open-browser`. 빌드는 `powershell -NoProfile -ExecutionPolicy Bypass -File server/build_hr_compare.ps1 -Version medicalradar-hr-compare-v1.0.0 -OutputDirectory <출력폴더>`.
- 패키지와 SHA-256 파일은 `D:\codex\의료레이더\프로젝트\MedicalRadar\releases\medicalradar-hr-compare-v1.0.0`에 있다.

# COM6 HRS Wi‑Fi 원신호 인수인계

상태는 인수인계 복사본 검증 완료다. `medicalradar-com6-wifi-handoff-v0.1.0` 태그의 [wifiCode 인수인계 안내](wifiCode/README.md)에 COM6용 Wi‑Fi 펌웨어, PC 수신기, I/Q 뷰어와 실행·복구 방법을 모았다. 복사본의 SHA-256, 펌웨어 빌드 입력 생성, 수신 테스트 5개와 뷰어 CLI를 검증했다. [CHG-0014](reports/CHG-0014.md)

# MedicalRadar COM3 릴리스

## 2026-12-07 · `medicalradar-com3-refactor-11` · 시리얼·1초 요약 출력
- COM3 앱을 refactor-11로 교체했다(SHA-256 `6731c283…`). HRP2는 그대로 두었다. 시리얼 `HRS-2026-0001`을 기록했다. 1초 요약 줄과 일별 CSV는 `MedicalRadar_backups\hrs_<시리얼>_<날짜>.csv`에 쌓인다. [CHG-0015](reports/CHG-0015.md)

## 2026-12-07 · `medicalradar-com3-refactor-10` · COM3 학습·적용·복원 검증 완료

- 기준 커밋 `2caabeabf9478e08020d731c01a5717eacd550f1`과 로컬 변경으로 빌드했다. 새 커밋·태그·푸시는 없었다. [COM3 앱 소스](firmware/src/main.cpp), [대시보드](server/dashboard.py), [학습·복원 코드](server/installation_setup.py), [변경·검증 보고서](reports/CHG-0013.md).
- `python -m platformio run --project-dir firmware -e hrs_com3 -e hrs_com3_hil`로 빌드하고 `python -B server/dashboard.py --port COM3`으로 실행한다. [일반 앱](releases/medicalradar-com3-refactor-10/firmware.bin), [Bandicam HRP2](releases/medicalradar-com3-refactor-10/bandicam-20261204.hrp2), [SHA256SUMS](releases/medicalradar-com3-refactor-10/SHA256SUMS), [사용법](AGENT_HANDOFF.md).
- 기존 Bandicam HRP2는 바이트 단위로 일치했다. 오프라인 천장 2,780과 Bandicam 4,658프레임, COM3 HIL 4,658프레임의 네 GUI 출력 차이는 0이었다. 일반 스트림 61.003초, 611쌍, 원시 캡처 180프레임 모두 무손실이었다. HIL BP2 최대 37.559 ms이며 별도 BV2 1초 기준은 최대 1,094.027 ms로 미충족이다.
- 실제 빈방 학습 CRC `5f4a81c1`을 적용한 뒤 재실·낙상 스트림을 확인했다. 대시보드로 원래 CRC `1f220638`을 복원하고 READY/RUN 및 재연결을 확인했다. COM3에는 refactor-10 일반 앱과 원래 Bandicam HRP2가 남아 있고 검증용 COM3 연결은 닫았다. COM6에는 접근하지 않았다.

## 2026-12-07 · `medicalradar-com3-refactor-9` · COM3 설치 및 공실 해제 검증 완료

- 기준 커밋 `2caabeabf9478e08020d731c01a5717eacd550f1`과 로컬 변경으로 빌드했다. [래치 로직](firmware/gui_parity/model.hpp), [앱](firmware/src/main.cpp), [대시보드](server/dashboard.py), [변경 보고서](reports/CHG-0012.md).
- `python -m platformio run --project-dir firmware -e hrs_com3 -e hrs_com3_hil`. [일반 앱](releases/medicalradar-com3-refactor-9/firmware.bin), [동일 HRP2](releases/medicalradar-com3-refactor-9/bandicam-20261204.hrp2), [SHA256SUMS](releases/medicalradar-com3-refactor-9/SHA256SUMS).
- 첫 재실 True 또는 바닥 5초 `P90−P10 <0.25 dB` 2초 연속 조건으로 해제한다. 절대 레벨, 형상, 기립을 해제에 쓰지 않는다. wire v6에서 보호자 수동 확인 버튼과 `C:FALL_ACK`를 추가했다. Bandicam 라벨 낙상 3266→3386 재실 해제, 기존 천장 2,780프레임·Bandicam 4,658프레임에서 GUI 네 출력 불일치 0.
- HIL 4,658프레임의 기존 출력과 새 래치 전이 일치, UART 초과·누락 0. BP2 최대 37.228 ms. 별도 BV2 1초 벤치마크는 1,085.994 ms로 미충족했다.
- COM3에서 복원 경보가 **12:18:19.458 KST, 프레임 75**에 `floor_quiet`로 자동 해제했다. 일반 앱 61.136초·612쌍 무누락, `dram_min=8,480 B`, `largest=5,364 B`. ROM `--no-stub`로 `0x10000`만 기록하고 COM3를 닫았다. [인수인계](AGENT_HANDOFF.md).

## 2026-12-07 · `medicalradar-com3-refactor-8` · COM3 설치 및 스트림 검증 완료

- 기준 커밋 `2caabeabf9478e08020d731c01a5717eacd550f1`과 기존·이번 로컬 변경으로 빌드했다. [상태 기계](firmware/gui_parity/model.hpp), [앱](firmware/src/main.cpp), [대시보드](server/dashboard.py), [변경·검증 보고서](reports/CHG-0011.md).
- `python -m platformio run --project-dir firmware -e hrs_com3 -e hrs_com3_hil`. [펌웨어](releases/medicalradar-com3-refactor-8/firmware.bin), [변경 없는 HRP2](releases/medicalradar-com3-refactor-8/bandicam-20261204.hrp2), [SHA256SUMS](releases/medicalradar-com3-refactor-8/SHA256SUMS).
- refactor-7에서 조용한 바닥 합계만으로 해제하던 경로를 제거했다. 최근 저상 반사 뒤 기립 확인과 HRP2 기반 공간 공실 조합 10초로 `floor_departure`를 검증한다. 재실 2초 경로와 GUI 이벤트는 그대로다. 새 75초 무동작 시험 기록의 C++ 상태 기계 재생에서 누워 있는 동안 경보를 유지했고 보고된 퇴실 12.765초 뒤 해제했다.
- COM3 HIL 4,658프레임에서 GUI 네 출력, 래치 및 공간 진단이 모두 일치했고 초과·누락은 0이었다. BP2 최대 37.262 ms. 기존 BV2 1초 벤치마크는 1,083.989 ms로 미충족했다.
- 일반 앱은 61.005초 동안 611쌍을 무누락 수신했고, 새 회복 근거 없이는 기존 래치를 유지했다. `dram_min=8,584 B`, `largest=5,364 B`. `--no-stub`로 앱 주소만 기록하고 COM3를 닫았다. 사용자가 대시보드에서 별도 확인할 수 있다. [인수인계](AGENT_HANDOFF.md).

## 2026-12-07 · `medicalradar-com3-refactor-7` · COM3 설치 및 공실 해제 검증 완료

- 기준 커밋 `2caabeabf9478e08020d731c01a5717eacd550f1`과 로컬 변경으로 빌드했다. [앱 소스](firmware/src/main.cpp), [공통 처리](firmware/gui_parity/spatial.cpp), [대시보드](server/dashboard.py), [검증 보고서](reports/CHG-0010.md).
- 빌드 명령은 `python -m platformio run --project-dir firmware -e hrs_com3 -e hrs_com3_hil`이다. [일반 앱](releases/medicalradar-com3-refactor-7/firmware.bin), [동일 HRP2](releases/medicalradar-com3-refactor-7/bandicam-20261204.hrp2), [SHA256SUMS](releases/medicalradar-com3-refactor-7/SHA256SUMS).
- Bandicam 현장 공실이 71.23–71.32 dB로 이동해 구간 72.750–73.000 dB에 한 번도 진입하지 않았다. 새 해제 범위는 HRP2 상대 71.1368–73.0168 dB, 5초 변동폭 0.10 dB 미만 상태가 연속 10초다. 재실 2초 확인은 유지했다. 새 진단은 wire v4 BP2에 있다. 오프라인 Bandicam 4,658프레임·천장 2,780프레임의 기존 네 출력 불일치 0이며 낙상 3266→3406 래치를 재현했다.
- COM3 free-run HIL 4,658프레임도 네 출력, 래치 및 진단값 모두 일치했고 UART 초과·누락은 0이었다. BP2 최대 35.845 ms. 별도 BV2 1초 벤치마크는 1,093.976 ms로 미충족했다.
- 실제 일반 앱이 재부팅 후 래치를 복원했으며 **11:09:12.253 KST, 프레임 170**에 72.11 dB / 0.02 dB, `floor_quiet`로 해제했다. 61.085초 612쌍, UART 초과·누락 0, `dram_min=8,520 B`, `largest=5,364 B`. `--no-stub`로 앱 `0x10000`만 기록했고 검증 후 COM3를 닫았다. 기설치 HRP2와 COM6를 변경하지 않았다. [인수인계](AGENT_HANDOFF.md).

## 2026-12-07 · `medicalradar-com3-refactor-6` · COM3 설치 및 검증 완료

- 기준 커밋 `2caabeabf9478e08020d731c01a5717eacd550f1`과 로컬 변경으로 빌드했다. [공통 처리기](firmware/gui_parity/spatial.cpp), [일반 앱](firmware/src/main.cpp), [대시보드](server/dashboard.py), [검증 보고서](reports/CHG-0009.md).
- 빌드 명령은 `python -m platformio run --project-dir firmware -e hrs_com3 -e hrs_com3_hil`이다. 일반 앱 정적 DRAM 123,996 B. [일반 앱](releases/medicalradar-com3-refactor-6/firmware.bin) 510,128 B, [기존 Bandicam HRP2](releases/medicalradar-com3-refactor-6/bandicam-20261204.hrp2), [SHA256SUMS](releases/medicalradar-com3-refactor-6/SHA256SUMS). 커밋과 태그를 추가하지 않았다.
- 오프라인 Bandicam 4,658프레임과 천장 2,780프레임의 GUI 네 출력 불일치 0. 낙상 래치는 3266에서 설정, 영상 마지막 3299에서도 유지, 재실 확인으로 3406에서 해제됐다.
- COM3 free-run HIL에서 4,658프레임 모두 기존 GUI 및 신규 래치가 일치했고 UART 초과·누락은 0이었다. BP2 최대 35.735 ms. 별도의 기존 BV2 1초 기준은 최대 1,092.999 ms로 미충족했다.
- 일반 앱은 `--no-stub`로 `0x10000`에만 설치했다. 61.007초 동안 611쌍을 무누락 수신한 뒤 COM3를 닫았다. 일반 앱 `dram_min=8,684 B`, `largest=5,364 B`. 실시간 측정은 공실이었으며 실제 낙상과 전원 차단 후 복구는 실시간 재현하지 않았다. HRP2와 COM6는 변경하지 않았다. [인수인계](AGENT_HANDOFF.md).

## 이전 릴리스

2026-12-04 · **medicalradar-com3-refactor-5** · 요청한 오프라인·COM3 실기 검증 완료

- 기준 커밋 `2caabeabf9478e08020d731c01a5717eacd550f1`과 로컬 변경을 함께 빌드했다. 변경 소스는 [COM3 펌웨어](firmware/src/main.cpp) 및 [재생 검증](validation/verify_hil.py)에 있다. 새 커밋이나 태그는 만들지 않았다.
- [일반 앱 firmware.bin](releases/medicalradar-com3-refactor-5/firmware.bin) 500,064 B. [변경 없는 Bandicam HRP2](releases/medicalradar-com3-refactor-5/bandicam-20261204.hrp2) 130,716 B. [SHA256SUMS](releases/medicalradar-com3-refactor-5/SHA256SUMS).
- 저장소 루트에서 `python -m platformio run --project-dir firmware -e hrs_com3`로 빌드한다. 일반 앱 정적 DRAM 123,948/327,680 B, Flash 499,701/1,966,080 B.
- 새 고우선순위 UART 태스크가 공간 분석·생체처리·USB 송신과 독립적으로 센서 바이트를 받는다. 기존 GUI 알고리즘은 바꾸지 않았다. Bandicam 4,658프레임과 기존 천장 2,780프레임의 오프라인 결과 차이는 네 항목 모두 0이다. [변경·검증 보고서](reports/CHG-0008.md).
- ACK 없는 10 Hz HIL 4,658프레임(재실 2,070프레임)에서 네 항목 차이와 UART 초과·누락이 0이었다. BP2 최대 35.416 ms, HIL 내부 힙 최소 8,072 B, 종료 시 최대 연속 빈 블록 3,700 B. 별도 BV2 1초 벤치마크는 최대 1,133.310 ms로 미충족했으며 기존 기준은 변경하지 않았다.
- COM3에는 일반 앱과 기존 HRP2가 설치돼 있다. 실제 레이더에서 61.003초 동안 BP2/BV2 611쌍을 10 Hz로 무누락 수신했다. 내부 힙 최소 8,740 B, 종료 시 최대 연속 빈 블록 6,388 B. 이 실측은 공실이었고, COM3는 닫혔다. CH9102에는 항상 `--no-stub`와 하드 타임아웃을 사용한다. [인수인계](AGENT_HANDOFF.md).

파형 이력 및 기존 캡처 재생 결과는 [CHG-0007](reports/CHG-0007.md)에 있고, Bandicam 라벨과 영상 시각은 [CHG-0006](reports/CHG-0006.md)에 있다.
