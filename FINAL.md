# MedicalRadar 최종 코드 위치

2026-12-03 · `gui-parity-cpp-1` · Git 태그 `fw/gui-parity-cpp-1`

**Windows GUI v0.1.36과 같은 네 값을 계산하는 C++ 소스는 [firmware/gui_parity](firmware/gui_parity)이다.** 완성된 빈방 기준을 사용한 PC 원신호 재생에서 네 값의 동등성을 검증했다. ESP32용 정적 라이브러리는 컴파일했고, 현재 COM3의 RAM 제약으로 보드 단독 실행과 설치는 보류했다.

| 항목 | 위치 |
|---|---|
| 다음 에이전트의 시작 문서 | [AGENT_HANDOFF.md](AGENT_HANDOFF.md) |
| 프레임 단위 진입점 | [processor.hpp](firmware/gui_parity/processor.hpp)의 `hrs::Processor::process_packet` |
| PC 검증 | `python -B validation/gui_parity.py verify`, `python -B validation/verify_gui_parity_gaps.py` |
| Windows 실행본 | [hrs-gui-parity.exe](releases/gui-parity-cpp-1/hrs-gui-parity.exe) |
| ESP32용 라이브러리 | [libhrs-gui-parity-esp32.a](releases/gui-parity-cpp-1/libhrs-gui-parity-esp32.a). 빌드는 `python -B validation/gui_parity.py build-esp-library` |
| 산출물 SHA-256 | [SHA256SUMS](releases/gui-parity-cpp-1/SHA256SUMS) |
| 검증 조건과 상세 결과 | [CHG-0002](reports/CHG-0002.md) |
| 기준 코드 및 데이터 | [Windows 판정 코드](reference_gui/combined/bed_monitor_core.py), [샘플 목록과 해시](validation/index.json) |

이전 COM3 서버 지시형 펌웨어 시험본은 `fw/medicalradar-com3-preview-1`에서 확인할 수 있다. 해당 버전은 GUI 동등성 비교에서 실패했다. [CHG-0001](reports/CHG-0001.md)
