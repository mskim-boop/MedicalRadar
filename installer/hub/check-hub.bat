@echo off
rem Shows whether the hub answers and which modules are connected.
curl.exe -s -m 5 http://127.0.0.1:8770/api/health
echo.
curl.exe -s -m 5 http://127.0.0.1:8770/api/live
echo.
pause
