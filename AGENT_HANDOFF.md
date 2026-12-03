# MedicalRadar 에이전트 인수인계

2026-12-03 · `gui-parity-cpp-1` · 기준 GUI Windows 병상 모니터 v0.1.36

**다음 에이전트는 [processor.hpp](firmware/gui_parity/processor.hpp)의 `hrs::Processor::process_packet`에서 시작한다.** 이 C++ 코드가 원본 TI UART 패킷과 설치 당시 빈방 기준을 받아 심박·호흡의 1분 평균, 침대 재실, 낙상 의심을 프레임마다 계산한다. PC 재생에서 GUI와 네 값이 같은 프레임에 나왔다. 이번 인수 범위에는 소스, Windows 실행본, ESP32 Xtensa용 정적 라이브러리가 있다.

## 즉시 재현

프로젝트 루트에서 실행한다. 수집 중인 장치와 COM 포트를 열 필요가 없다.

```powershell
Set-Location 'C:\Users\JCOMS_Lab2\orca\projects\MedicalRadar'
python -B validation/gui_parity.py verify
python -B validation/verify_gui_parity_gaps.py
```

첫 명령은 C++를 빌드하고 실측 5건의 저장 기준값과 모든 프레임을 비교한다. 정상 종료는 0이며 네 항목의 `differences`는 각각 0이다. 두 번째 명령은 같은 실측 신호에서 짧은 누락과 긴 단절, 32비트 프레임 번호 순환이 있을 때에도 GUI와 같은 시점에 값을 유지하거나 비우는지 검증한다. Python 의존성은 `validation/requirements-gui.txt`다. Windows 검증 환경은 Python 3.14, GNU g++ 13이다.

한 기록의 결과만 출력하는 방법은 아래와 같다. 정답 CSV가 없는 새 기록도 `metadata.json`, `background_initial/`, `uart.bin`이 있으면 처리한다. 네 출력에 프레임 번호를 붙인 CSV가 표준 출력에 나온다. 빈 생체값은 공란, 재실은 `present/empty/unknown`, 낙상은 해당 프레임에서 0 또는 1이다.

```powershell
python -B validation/gui_parity.py --exe releases/gui-parity-cpp-1/hrs-gui-parity.exe run validation/samples/lying_forward
```

별도 Windows GUI 원본 기록을 검증할 때에는 `python -B validation/gui_parity.py verify-record <기록폴더>`를 사용한다. `frame_times.csv`의 실제 프레임과 시간을 이용해 고정한 GUI 코드를 독립적으로 실행하고 C++ 출력과 비교한다. 새 Orca 워크트리에서는 `$env:MEDICALRADAR_SAMPLES = 'C:\Users\JCOMS_Lab2\orca\projects\MedicalRadar\validation\samples'`로 로컬 실측 폴더를 공유할 수 있다.

## 무엇이 같았는가

비교 기준은 네 항목의 **프레임 번호, 공란 여부, 재실 상태, 낙상 이벤트, 반올림 전의 심박·호흡 평균값**이다. 샘플의 출력 CSV는 검증기만 읽는다. C++ 실행본의 입력은 미리 준비한 설치 프로필 한 개와 `uart.bin` 두 파일이다. 설치 프로필 생성은 기록의 빈방 기준과 센서의 기하·채널 설정만 사용한다.

| 검증 구간 | 프레임 수 | GUI와 C++ 결과 |
|---|---:|---|
| 빈 침대 2건, 연속 재실, 침대 왼쪽 기립, 왼쪽 바닥 낙상 | 3,080 | 네 항목 모두 불일치 0 |
| 위 샘플을 만들 때 사용하지 않은 원본 기록 6건 | 17,548 | 네 항목 모두 불일치 0 |
| 13:49:37 연속 재실 원본 전체 | 3,705 | 심박 2,196, 호흡 2,716프레임 출력. 경보 0. 첫 1,800프레임은 위 샘플에 포함 |
| 누락·순환 회귀 시험 | 1,785 | 네 항목 모두 불일치 0. 측정이 사라진 시점도 일치 |

누운 샘플에서 첫 재실은 수집 경과 13.365초, 첫 호흡은 73.372초, 첫 심박은 79.367초다. 벽 설치 왼쪽 바닥 낙상 경보는 14.309초다. 현장 낙상 민감도를 확인하려면 천장 설치에서 실제 낙상이라고 표시한 독립 기록이 추가로 필요하다. 각 원본 기록의 시각과 결과는 [CHG-0002](reports/CHG-0002.md)에 있다.

## 소스와 장치 이식

| 파일 | 담당 처리 |
|---|---|
| [processor.cpp](firmware/gui_parity/processor.cpp) | 한 패킷에서 12가상채널 I/Q와 점군을 읽어 재실·낙상·생체 계산을 순서대로 실행 |
| [spatial.cpp](firmware/gui_parity/spatial.cpp) | 20프레임 I/Q 변동과 5프레임 빔 파워, 침대 높이 후보의 지속·재획득, 3초 재실, 기립 시 낙상 억제 |
| [empty_power_fall.c](firmware/src/empty_power_fall.c) | 공실일 때 원본 바닥 반사파워 변화를 5초간 대조하고 경보 프레임 계산 |
| [vitals.cpp](firmware/gui_parity/vitals.cpp) | 재실 중 400프레임 위상 이력, 채널 선정, 짧은 공백 보간, 유효 후보 추적, 60초 이동평균과 미출력 처리 |
| [spectrum.cpp](firmware/gui_parity/spectrum.cpp) | 대역 필터, VMD 호흡 후보, 호흡 고조파를 제외한 심박 스펙트럼 후보 |
| [gui_parity.py](validation/gui_parity.py) | 프로필 변환, PC·Xtensa 컴파일, 저장 기록 대조 |
| [replay.cpp](firmware/gui_parity/replay.cpp) | PC에서 정적 프로필과 UART 파일을 읽는 명령행 진입점 |

`python -B validation/gui_parity.py build-esp-library`는 동일 계산 소스를 Xtensa용으로 컴파일한다. 산출물은 `libhrs-gui-parity-esp32.a`다. 현재 구현은 재실 시 원본 이력만 `33 × 12 × 400 × 4 = 633,600 B`를 요구하고 여기에 빔 파워 배열, VMD·FFT 작업 공간이 추가된다. COM3의 빌드 기준 데이터 RAM은 327,680 B다. **이 버전의 검증 범위는 PC에서의 출력 동등성과 Xtensa 컴파일까지다. COM3 단독 실행과 플래시는 보류 상태다.**

다음 리팩토링은 `gui_parity` 코드의 저장 구조를 바꿀 때마다 동일성 검사를 반복한다. 12채널 경로 선택, 짧은 누락에서의 분수 I/Q 보간, 낙상 프레임, 출력 공란까지 보존한다. 장치에서 쓸 빈방 학습·NVS 입력은 현재 `Profile`이 받는 기준과 값이 일치해야 한다. 이후 보드에 링크할 때에는 실제 최대 힙, 스택, 프레임 처리시간과 10 Hz 연속 수신을 측정한다. 사용자가 지정한 대상은 COM3 한 대다.

이전 4채널 시험 후보는 태그 `fw/medicalradar-com3-preview-1`과 `firmware/src/server_empty.h`에 보존했다. 해당 후보의 불일치 수치는 [이전 검증 보고서](reports/CHG-0001.md)에 있다.
