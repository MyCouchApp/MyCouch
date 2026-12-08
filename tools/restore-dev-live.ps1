param([Parameter(Mandatory=$true)][string]$Snapshot, [switch]$Apply)
$ErrorActionPreference = 'Stop'
Set-Location 'C:\Scripts\MyCouchDev'
if (-not $Apply) { throw 'Explicit -Apply required.' }
function Assert-Stopped {
    if ((Get-ScheduledTask -TaskName 'MyCouchDev').State -ne 'Ready' -or (Get-NetTCPConnection -LocalPort 8090 -State Listen -ErrorAction SilentlyContinue)) { throw 'MyCouchDev must be stopped.' }
    $processes = Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'"
    if ($processes | Where-Object { $_.CommandLine -match '(?i)MyCouchDev[\\/]+app\.py' }) { throw 'Application process still exists.' }
}
Assert-Stopped
if ($env:MYCOUCH_DATA_DIR) { throw 'Custom data directory unsupported.' }
$output = & .\.venv\Scripts\python.exe .\tools\restore-dev-state.py $Snapshot
if ($LASTEXITCODE -ne 0) { throw 'Recovery preparation failed.' }
$line = @($output | Where-Object { $_ -like 'Prepared recovery: *' })
if ($line.Count -ne 1) { throw 'Unexpected recovery output.' }
$stage = $line[0].Substring('Prepared recovery: '.Length)
if ($stage -notmatch '^C:\\Scripts\\MyCouchDev-Recovery\\prepared-restore-[a-zA-Z0-9_-]+$') { throw 'Unexpected staging path.' }
if (-not (Test-Path -LiteralPath (Join-Path $stage 'COMPLETE'))) { throw 'Incomplete staging.' }
Assert-Stopped
$failed = Join-Path $stage 'failed-state'
New-Item -ItemType Directory -Path $failed | Out-Null
$names = @('auditor.db','auditor-cache.db')
# Preserve all originals before replacing either database.
foreach ($name in $names) {
    foreach ($suffix in @('','-wal','-shm','-journal')) {
        $file = $name + $suffix
        if (Test-Path -LiteralPath $file) { Copy-Item -LiteralPath $file -Destination $failed }
    }
}
Set-Content -LiteralPath (Join-Path $stage 'RESTORE-PENDING') -Value 'Do not start application until recovery completes.'
foreach ($name in $names) {
    Assert-Stopped
    foreach ($suffix in @('-wal','-shm','-journal')) {
        $file = $name + $suffix
        if (Test-Path -LiteralPath $file) { Remove-Item -LiteralPath $file }
    }
    Copy-Item -LiteralPath (Join-Path $stage $name) -Destination $name -Force
}
Set-Content -LiteralPath (Join-Path $stage 'RESTORE-COMPLETE') -Value 'Both databases replaced.'
Remove-Item -LiteralPath (Join-Path $stage 'RESTORE-PENDING')
Write-Output "Database restoration complete. Failed state: $failed"
