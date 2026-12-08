$ErrorActionPreference = 'Stop'
Set-Location 'C:\Scripts\MyCouchDev'
$root = 'C:\Scripts\MyCouchDev-Worker'
$request = Join-Path $root 'request.json'
$status = Join-Path $root 'status.json'
$lock = [System.IO.File]::Open((Join-Path $root 'worker.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
function Publish-Status($state, $message) {
    $temp = Join-Path $root 'status.tmp'
    @{ state = $state; message = $message; timestamp = [DateTime]::UtcNow.ToString('o') } | ConvertTo-Json | Set-Content -LiteralPath $temp -Encoding UTF8
    Move-Item -LiteralPath $temp -Destination $status -Force
}
try {
    if (-not (Test-Path -LiteralPath $request)) { return }
    $plan = Get-Content -LiteralPath $request -Raw | ConvertFrom-Json
    Remove-Item -LiteralPath $request
    if ($plan.target -notmatch '^[0-9a-f]{40}$' -or $plan.action -ne 'check') { throw 'Only fixed-target check requests are currently enabled.' }
    Publish-Status 'checking' 'Checking development update'
    $result = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\tools\check-dev-update.ps1'
    if ($LASTEXITCODE -ne 0) { throw 'Update check failed.' }
    $available = $result | ConvertFrom-Json
    if ($available.Available -ne $plan.target) { throw 'Target changed; request a fresh check.' }
    Publish-Status 'checked' 'Requested development target verified'
} catch {
    Publish-Status 'failed' 'Worker check failed; inspect locally.'
    throw
} finally {
    $lock.Dispose()
}
