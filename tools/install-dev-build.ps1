param([switch]$Apply, [switch]$TestRollback, [string]$ExpectedTarget)
$ErrorActionPreference = 'Stop'
Set-Location 'C:\Scripts\MyCouchDev'
function Git-Checked {
    $result = & git -c core.quotePath=false @args
    if ($LASTEXITCODE -ne 0) { throw "Git failed: $args" }
    return $result
}
function Wait-Build([string]$Commit) {
    for ($i=0; $i -lt 30; $i++) {
        try {
            $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8090/_dev/health' -TimeoutSec 3
            if ($health.status -eq 'ok' -and $health.build -eq $Commit) { return }
        } catch {}
        Start-Sleep -Seconds 2
    }
    throw "Build readiness failed: $Commit"
}
function Stop-App {
    Stop-ScheduledTask -TaskName 'MyCouchDev'
    for ($i=0; $i -lt 30; $i++) {
        if ((Get-ScheduledTask -TaskName 'MyCouchDev').State -eq 'Ready' -and -not (Get-NetTCPConnection -LocalPort 8090 -State Listen -ErrorAction SilentlyContinue)) { return }
        Start-Sleep -Seconds 2
    }
    throw 'Application did not stop.'
}
$mutex = New-Object System.Threading.Mutex($false, 'Global\MyCouchDevInstaller')
if (-not $mutex.WaitOne(0)) { $mutex.Dispose(); throw 'Another installer is running.' }
try {
    $check = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\tools\check-dev-update.ps1'
    if ($LASTEXITCODE -ne 0) { throw 'Preflight failed.' }
    $plan = $check | ConvertFrom-Json
    if ($ExpectedTarget -and ($ExpectedTarget -notmatch '^[0-9a-f]{40} { Write-Output 'Already up to date.'; return }
    $plan | ConvertTo-Json -Depth 4
    # Permit controlled app.py updates with database recovery; dependencies remain blocked.
    foreach ($path in $plan.ChangedFiles) {
        if ($path -notmatch '^(app\.py|docs/[a-zA-Z0-9_-]+\.md|static/[a-zA-Z0-9_-]+\.css|templates/[a-zA-Z0-9_-]+\.html)$') { throw "Unsupported change: $path" }
    }
    if (-not $Apply) { Write-Output 'Preview only.'; return }
    Wait-Build $plan.Installed
    $restoreRequired = $false
    $applicationChange = $plan.ChangedFiles -contains 'app.py'
    try {
        Stop-App
        if ((Git-Checked rev-parse HEAD) -ne $plan.Installed -or (Git-Checked status --porcelain)) { throw 'Working tree changed.' }
        $snapshot = & .\.venv\Scripts\python.exe .\tools\backup-dev-state.py
        if ($LASTEXITCODE -ne 0 -or -not $snapshot) { throw 'Recovery snapshot failed.' }
        & .\.venv\Scripts\python.exe .\tools\verify-dev-recovery.py $snapshot
        if ($LASTEXITCODE -ne 0) { throw 'Recovery verification failed.' }
        Write-Output "Recovery point: $snapshot"
        Git-Checked merge --ff-only $plan.Available
        $restoreRequired = $applicationChange
        Start-ScheduledTask -TaskName 'MyCouchDev'
        Wait-Build $plan.Available
        if ($TestRollback) { throw 'Intentional recovery test.' }
        Write-Output 'Installation and build readiness: PASS'
    } catch {
        $failure = $_
        Stop-App
        $current = Git-Checked rev-parse HEAD
        if ($current -ne $plan.Installed -and $current -ne $plan.Available) { throw 'Unexpected HEAD; manual recovery required.' }
        if (Git-Checked status --porcelain) { throw 'Working tree changed; manual recovery required.' }
        if ($current -eq $plan.Available) { Git-Checked reset --keep $plan.Installed }
        if ($restoreRequired) {
            & powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\tools\restore-dev-live.ps1' -Snapshot $snapshot -Apply
            if ($LASTEXITCODE -ne 0) { throw 'Database restoration failed. Application left stopped; manual recovery required.' }
        }
        Start-ScheduledTask -TaskName 'MyCouchDev'
        Wait-Build $plan.Installed
        Write-Output "Rollback verified: $($plan.Installed)"
        if (-not $TestRollback -or $failure.Exception.Message -ne 'Intentional recovery test.') { throw $failure }
    }
} finally {
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
 -or $plan.Available -ne $ExpectedTarget)) { throw 'Requested target no longer matches GitHub.' }
    if (-not $plan.UpdateAvailable) { Write-Output 'Already up to date.'; return }
    $plan | ConvertTo-Json -Depth 4
    # Permit controlled app.py updates with database recovery; dependencies remain blocked.
    foreach ($path in $plan.ChangedFiles) {
        if ($path -notmatch '^(app\.py|docs/[a-zA-Z0-9_-]+\.md|static/[a-zA-Z0-9_-]+\.css|templates/[a-zA-Z0-9_-]+\.html)$') { throw "Unsupported change: $path" }
    }
    if (-not $Apply) { Write-Output 'Preview only.'; return }
    Wait-Build $plan.Installed
    $restoreRequired = $false
    $applicationChange = $plan.ChangedFiles -contains 'app.py'
    try {
        Stop-App
        if ((Git-Checked rev-parse HEAD) -ne $plan.Installed -or (Git-Checked status --porcelain)) { throw 'Working tree changed.' }
        $snapshot = & .\.venv\Scripts\python.exe .\tools\backup-dev-state.py
        if ($LASTEXITCODE -ne 0 -or -not $snapshot) { throw 'Recovery snapshot failed.' }
        & .\.venv\Scripts\python.exe .\tools\verify-dev-recovery.py $snapshot
        if ($LASTEXITCODE -ne 0) { throw 'Recovery verification failed.' }
        Write-Output "Recovery point: $snapshot"
        Git-Checked merge --ff-only $plan.Available
        $restoreRequired = $applicationChange
        Start-ScheduledTask -TaskName 'MyCouchDev'
        Wait-Build $plan.Available
        if ($TestRollback) { throw 'Intentional recovery test.' }
        Write-Output 'Installation and build readiness: PASS'
    } catch {
        $failure = $_
        Stop-App
        $current = Git-Checked rev-parse HEAD
        if ($current -ne $plan.Installed -and $current -ne $plan.Available) { throw 'Unexpected HEAD; manual recovery required.' }
        if (Git-Checked status --porcelain) { throw 'Working tree changed; manual recovery required.' }
        if ($current -eq $plan.Available) { Git-Checked reset --keep $plan.Installed }
        if ($restoreRequired) {
            & powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\tools\restore-dev-live.ps1' -Snapshot $snapshot -Apply
            if ($LASTEXITCODE -ne 0) { throw 'Database restoration failed. Application left stopped; manual recovery required.' }
        }
        Start-ScheduledTask -TaskName 'MyCouchDev'
        Wait-Build $plan.Installed
        Write-Output "Rollback verified: $($plan.Installed)"
        if (-not $TestRollback -or $failure.Exception.Message -ne 'Intentional recovery test.') { throw $failure }
    }
} finally {
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
