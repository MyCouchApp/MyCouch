param([switch]$Apply)
$ErrorActionPreference = 'Stop'
Set-Location 'C:\Scripts\MyCouchDev'
function Git-Checked {
    $result = & git @args
    if ($LASTEXITCODE -ne 0) { throw "Git failed: $args" }
    return $result
}
$check = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\tools\check-dev-update.ps1'
if ($LASTEXITCODE -ne 0) { throw 'Preflight failed.' }
$plan = $check | ConvertFrom-Json
if (-not $plan.UpdateAvailable) { Write-Output 'Already up to date.'; exit 0 }
$plan | ConvertTo-Json -Depth 4
if (-not $Apply) { Write-Output 'Preview only. No installation performed.'; exit 0 }
# Initial installer deliberately supports documentation-only updates.
foreach ($path in $plan.ChangedFiles) {
    if ($path -notmatch '^docs/[a-zA-Z0-9_-]+\.md$') { throw "Initial installer refuses non-documentation change: $path" }
}
if ((Git-Checked rev-parse HEAD) -ne $plan.Installed) { throw 'Installed commit changed.' }
if (Git-Checked status --porcelain) { throw 'Working tree changed.' }
Git-Checked merge --ff-only $plan.Available
Write-Output 'Documentation update installed. No restart required.'
