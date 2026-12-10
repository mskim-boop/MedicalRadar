@echo off
setlocal
set "COMPARE_ROOT=%~dp0"
if exist "%COMPARE_ROOT%HRS-Garmin-Compare.exe" (
  "%COMPARE_ROOT%HRS-Garmin-Compare.exe" --open-browser %*
) else (
  py -3 -B "%COMPARE_ROOT%hr_compare.py" --open-browser %*
)
set "COMPARE_EXIT=%ERRORLEVEL%"
if not "%COMPARE_EXIT%"=="0" pause
exit /b %COMPARE_EXIT%
