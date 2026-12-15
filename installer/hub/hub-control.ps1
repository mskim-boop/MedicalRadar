param([ValidateSet('stop', 'start')][string]$Action, [string]$HubDir = $PSScriptRoot)
# MedicalRadar hub: stop or start the one hidden hub (start-hub-hidden.vbs runs it at sign-in).
$ErrorActionPreference = 'Stop'
$HubDir = (Resolve-Path $HubDir).Path
$bat = Join-Path $HubDir 'start-hub.bat'
$vbs = Join-Path $HubDir 'start-hub-hidden.vbs'

function Stop-Hub {
  $me = $PID
  $procs = Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $me -and $_.CommandLine -and (
      ($_.Name -eq 'cmd.exe' -and $_.CommandLine -like "*$bat*") -or
      ($_.Name -eq 'python.exe' -and $_.CommandLine -like '*app\server\hub.py*' -and $_.ExecutablePath -like "$HubDir\*")) }
  # the restart loops first, so they cannot start the hub again
  foreach ($p in ($procs | Sort-Object { $_.Name -ne 'cmd.exe' })) {
    Write-Host "  stop $($p.Name) $($p.ProcessId)"
    try { Stop-Process -Id $p.ProcessId -Force } catch {}
  }
  foreach ($i in 1..20) {
    $busy = Get-NetTCPConnection -LocalPort 55011 -State Listen -ErrorAction SilentlyContinue
    if (-not $busy) { return }
    Start-Sleep -Milliseconds 500
  }
  throw 'port 55011 is still in use'
}

function Start-Hub {
  Start-Process -FilePath 'wscript.exe' -ArgumentList ('"' + $vbs + '"') -WorkingDirectory $HubDir
  foreach ($i in 1..40) {
    Start-Sleep -Milliseconds 750
    if (Get-NetTCPConnection -LocalPort 55011 -State Listen -ErrorAction SilentlyContinue) { return $true }
  }
  return $false
}

if ($Action -eq 'stop') { Stop-Hub; Write-Host '허브를 껐습니다.'; exit 0 }
if ($Action -eq 'start') { if (Start-Hub) { Write-Host '허브가 켜졌습니다.'; exit 0 } else { Write-Host '[오류] 허브가 30초 안에 켜지지 않았습니다. logs\hub.log 를 확인하세요.'; exit 1 } }
