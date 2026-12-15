@echo off
chcp 65001 >nul
rem MedicalRadar hub: modules connect on TCP 55011, the dashboard API on 8770.
rem Settings chosen in setup are in hub-args.txt. Restarts itself if it stops.
rem Only one copy runs: a second start finds logs\hub.lock taken and quits.
rem Normally started hidden by start-hub-hidden.vbs (Startup), so closing a window cannot stop it.
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set HUB_ARGS=
if exist hub-args.txt set /p HUB_ARGS=<hub-args.txt
title MedicalRadar hub
if not exist logs mkdir logs
2>nul (
  9>"logs\hub.lock" call :loop
) || (
  echo 허브가 이미 실행 중입니다. 새로 켜지 않습니다.
  echo 허브 상태: check-hub.bat , 허브 끄기: stop-hub.bat
  timeout /t 8 >nul
)
exit /b

:loop
echo %date% %time% hub start>> "logs\hub.log"
"python\python.exe" -B -u "app\server\hub.py" --bind 0.0.0.0 --key-file "key\com3-wifi.key" --db "data\medicalradar.db" --profiles "data\profiles" %HUB_ARGS% >> "logs\hub.log" 2>&1
echo %date% %time% hub stopped, restarting in 10 s>> "logs\hub.log"
timeout /t 10 /nobreak >nul
goto loop
