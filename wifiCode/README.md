# HRS COM6 Wi‑Fi 원신호 인수인계

패키지 `medicalradar-com6-wifi-handoff-v0.1.0` · 2026-12-07

## 바로 확인하기

이 PC에서 마지막으로 검증한 경로는 `HRS 192.168.0.7 → jcoms_health → 유선 PC 192.168.0.4:55010`이다. ESP32가 TI 레이더의 원신호를 TLS-PSK로 보내면 PC 수신기가 `hrs-wifi-*.bin`을 저장한다. 뷰어는 최신 파일을 읽어 128개 거리 빈의 TI TLV 8 I/Q와 가상 안테나 12개를 표시한다. I/Q는 레인지 FFT 값이다.

기존 수신기가 켜져 있으면 수신기는 그대로 두고 뷰어만 열면 된다. 이 PC의 수신 폴더, 기존 키 경로와 실행 명령은 `LOCAL_SETUP.md`에 있다. 새 환경에서는 Wi‑Fi 암호와 HRS에 설정된 32바이트 TLS PSK를 담당자에게 별도로 인계받는다.

## Windows 실행

패키지 루트에서 시작한다. 확인한 환경은 Python 3.14.5, Tk 8.6이고, Python의 `ssl.HAS_PSK`가 `True`여야 한다.

```powershell
Set-Location .\pc
python -m pip install -r requirements.txt
python -B -c 'import ssl, tkinter; print(ssl.HAS_PSK, tkinter.TkVersion)'
```

수신기를 먼저 실행한다. `$pcAddress`는 HRS에 저장된 목적지와 같아야 하며, `$keyFile`은 HRS와 일치하는 32바이트 키를 64자리 16진수로 저장한 파일이다. Windows 방화벽이 사용 중인 Python의 TCP 55010 인바운드를 허용하는지 확인한다.

```powershell
$pcAddress = '192.168.0.4'
$captureFolder = 'D:\codex\의료레이더\수신데이터\HRS_COM6_WiFi'
$keyFile = Read-Host '기존 TLS PSK 파일 경로'
python -B hrs_wifi_receive.py listen --bind $pcAddress --port 55010 --key-file $keyFile --output $captureFolder
```

다른 PowerShell 창에서 같은 `pc` 폴더로 이동하고 뷰어를 연다. 기존 `.bin`이 있는 폴더도 열 수 있다.

```powershell
python -B hrs_wifi_iq_viewer.py 'D:\codex\의료레이더\수신데이터\HRS_COM6_WiFi'
```

파형 창을 닫아도 수신과 파일 저장은 계속된다. 수신을 끝낼 때는 수신기 콘솔에서 `Ctrl+C`를 누른다. 뷰어에 `새 프레임 대기`가 뜨면 이전 파형과 마지막 수신 시각이 표시된다.

## 장치 설정과 원신호가 멈출 때

- 등록한 장치는 ESP32-PICO-D4가 달린 COM6 HRS이며 USB 일련번호는 `54FC021386`이다. COM 번호가 바뀌면 `python -m serial.tools.list_ports -v`로 같은 일련번호를 찾는다. `python -B hrs_wifi_receive.py mode --usb COM6 --device 54FC021386`으로 모드와 `uart_bytes`를 읽을 수 있다.
- SSID, PC 주소 또는 PSK를 바꿀 때만 `python -B hrs_wifi_receive.py provision --usb COM6 --device 54FC021386 --pc $pcAddress --port 55010 --key-file $keyFile`을 실행한다. SSID와 Wi‑Fi 암호를 콘솔에서 입력하고 저장 응답을 확인한 뒤 ESP32를 재시작한다. 경로에 키 파일이 없으면 `provision`이 새 키를 만들므로, 같은 파일로 PC 수신기를 켠다.
- `raw_only` 모드에서는 ESP32 내부 하이브리드 병상 처리와 USB `RAW1` 수집이 꺼진다. 모드를 변경하려면 `mode`에 `--profile raw-only` 또는 `--profile hybrid`를 붙이고 ESP32를 재시작한다. 설정과 검증은 [CHG-0210](reports/CHG-0210.md)에 있다.
- TLS가 연결되어도 `uart_bytes`가 여러 초 동안 증가하지 않으면 TI에서 새 원신호가 들어오지 않는 상태다. 기존 프로필에서는 재시작 뒤 수십 초 이내에 멈춘 적이 있다. 점군 피크 그룹화를 활성화한 프로필은 약 90초의 UART 증가와 이후 PC 파일 증가를 확인했다. 이는 TI RAM 설정이며 TI 또는 ESP32를 재시작하면 기본 프로필이 적용된다. [실측 및 한계](reports/CHG-0212.md)

이미 수신 중이면 다음 복구 절차를 실행할 필요가 없다. TI 입력 정지 시 다른 COM6 앱을 닫고 `pc` 폴더의 PowerShell에서 실행한다. `RESET_RUN`이 TI를 재시작하고, 프로필 적용이 실패하면 내장 프로필로 다시 시작한다.

```powershell
@'
from argparse import Namespace
from combined.combined_transport import configure
from hrs_wifi_receive import checked_usb_link

link = checked_usb_link(Namespace(usb='COM6', device='54FC021386'))
try:
    link.cmd('RESET_RUN')
    link.pump(4)
    if b'VENDOR_RUN_RESET' not in link.status:
        raise RuntimeError('TI reset acknowledgment missing')
    try:
        configure(link, 'profile_bed_grouped.cfg')
    except (RuntimeError, TimeoutError):
        link.cmd('RESET_RUN')
        link.pump(4)
        raise
finally:
    link.close()
'@ | python -B -
```

## 펌웨어 파일과 재빌드

- [릴리스 폴더](firmware/releases/hrs-com6-wifi-v0.1.0-rc.2)에는 COM6용 ESP32 앱 `.bin`과 SHA-256, 소스 패치가 있다. 앱 버전은 `hrs-com6-wifi-v0.1.0-rc.2`, 원본 소스 커밋은 `8f745f3f04c8ce4977e934a0fc641c0c439fab2d`이다. 로컬 인수인계 폴더에는 이미지도 복사했다. Git에서 패키지를 옮길 경우 `.bin`은 SHA-256을 대조해 별도로 가져온다.
- 이미지 1,044,416바이트, SHA-256 `0e2384c1eb350256897fa8d236e96b9d7857c087a683cbd3f119234967c33b36`이다. ESP32 앱 이미지이며, 과거 실물에서는 검증한 파티션의 앱 슬롯 `0x10000`, `0x1f0000`을 사용했다. 재설치 시 장치 일련번호와 파티션을 확인하고 기존 플래시를 백업한다. 정상 작동 중인 COM6에는 재설치할 이유가 없다. [설치와 복구](reports/CHG-0210.md)
- `firmware/source`는 원본 `hrs-hybrid-v0.3.0` 커밋 `713ab8e3ed047d621d9563720a7573259af6423c`에서 빌드에 필요한 파일을 추출해 패치를 적용한 트리다. 새로 패치를 적용할 때는 릴리스 패치를 원본 기준 커밋에 적용한다. Windows 수신기와 뷰어는 원본 `hrs-wifi-iq-viewer-v0.1.0` 커밋 `3e153b753469eabf6942cee8afba61d60fe85673`에서 추출했다.

패키지 루트에서 실행한다. 전체 빌드에는 PlatformIO와 NumPy가 필요하며 설정은 `espressif32@7.0.1`과 Arduino ESP32 2.0.17을 사용한다.

```powershell
$release = '.\firmware\releases\hrs-com6-wifi-v0.1.0-rc.2'
Get-FileHash (Join-Path $release 'HRS_COM6_WiFi_Raw_ESP32.bin') -Algorithm SHA256
Get-Content (Join-Path $release 'SHA256SUMS')
python -B .\firmware\source\firmware\patient_bridge\build_hybrid.py .\build\com6-stage --stage-only
python -B .\firmware\source\firmware\patient_bridge\build_hybrid.py .\build\com6
```

이번 패키지에서 확인한 항목은 바이너리 SHA-256, 펌웨어 빌드 입력 생성, PC 수신기 5개 단위 테스트와 뷰어 CLI 실행이다. 과거 실물 수신은 [Wi‑Fi 설정](reports/CHG-0211.md)과 [I/Q 표시](reports/CHG-0212.md)에 기록되어 있다.
