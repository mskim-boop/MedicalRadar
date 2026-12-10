param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9.-]*$')]
    [string]$Version,
    [string]$OutputDirectory,
    [string]$Python = 'python'
)

# Build with Windows x64 CPython and: python -m pip install bleak==3.0.2 pyinstaller==6.22.3
$ErrorActionPreference = 'Stop'
$stagingRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\build\hr-compare'))
if (-not $OutputDirectory) { $OutputDirectory = Join-Path $stagingRoot $Version }
$outputRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)
New-Item -ItemType Directory -Path $outputRoot -Force | Out-Null
$archiveName = "HRS-Garmin-Compare-$Version.zip"
$archivePath = Join-Path $outputRoot $archiveName
$checksumPath = Join-Path $outputRoot 'SHA256SUMS'
if ((Test-Path -LiteralPath $archivePath) -or (Test-Path -LiteralPath $checksumPath)) {
    throw 'The output directory already contains this archive or a SHA256SUMS file. Use an empty, version-specific output directory.'
}

New-Item -ItemType Directory -Path $stagingRoot -Force | Out-Null
$stageName = 'package-' + [guid]::NewGuid().ToString('N')
$stage = Join-Path $stagingRoot $stageName
New-Item -ItemType Directory -Path $stage | Out-Null
try {
    & $Python -c "import platform, struct; import bleak, PyInstaller; assert platform.system() == 'Windows' and struct.calcsize('P') == 8 and platform.machine().upper() in ('AMD64', 'X86_64'), 'Windows x64 Python required'"
    if ($LASTEXITCODE -ne 0) { throw 'Windows x64 Python, Bleak, and PyInstaller are required.' }

    $dist = Join-Path $stage 'dist'
    $binaryName = 'HRS-Garmin-Compare'
    $page = Join-Path $PSScriptRoot 'hr_compare.html'
    $entry = Join-Path $PSScriptRoot 'hr_compare.py'
    $pyInstallerArgs = @(
        '-m', 'PyInstaller', '--noconfirm', '--onedir', '--noupx', '--console',
        '--name', $binaryName, '--distpath', $dist, '--workpath', (Join-Path $stage 'work'),
        '--specpath', $stage, '--add-data', "$page;.",
        '--collect-submodules', 'bleak.backends.winrt', '--collect-submodules', 'winrt', $entry
    )
    & $Python @pyInstallerArgs
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller packaging failed.' }

    $bundle = Join-Path $dist $binaryName
    $exe = Join-Path $bundle "$binaryName.exe"
    & $exe --help
    if ($LASTEXITCODE -ne 0) { throw 'The bundled comparison executable did not start.' }
    & $exe --check-ble
    if ($LASTEXITCODE -ne 0) { throw 'The bundled comparison executable could not load the Windows Bluetooth backend.' }
    if (-not (Test-Path -LiteralPath (Join-Path $bundle '_internal\hr_compare.html'))) {
        throw 'The packaged comparison page is missing.'
    }
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'hr_compare_start.cmd') -Destination (Join-Path $bundle 'Start-Compare.cmd')
    Compress-Archive -LiteralPath $bundle -DestinationPath $archivePath -CompressionLevel Optimal
    $hash = (Get-FileHash -LiteralPath $archivePath -Algorithm SHA256).Hash.ToLowerInvariant()
    Set-Content -LiteralPath $checksumPath -Encoding ascii -Value "$hash  $archiveName"
    Write-Output $archivePath
    Write-Output "$hash  $archiveName"
} finally {
    $resolvedStage = (Resolve-Path -LiteralPath $stage).ProviderPath
    $resolvedRoot = (Resolve-Path -LiteralPath $stagingRoot).ProviderPath
    if ([IO.Path]::GetDirectoryName($resolvedStage) -ceq $resolvedRoot -and
        [IO.Path]::GetFileName($resolvedStage) -ceq $stageName) {
        Remove-Item -LiteralPath $resolvedStage -Recurse -Force
    }
}
