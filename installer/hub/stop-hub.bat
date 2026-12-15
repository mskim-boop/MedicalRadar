@echo off
chcp 65001 >nul
rem MedicalRadar hub: stop the hub and its restart loop (for maintenance). Start again: start-hub-hidden.vbs or sign in again.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0hub-control.ps1" -Action stop -HubDir "%~dp0."
echo 다시 켜려면 시작 메뉴의 MedicalRadar 폴더에서 [허브 켜기]를 누르세요.
pause
