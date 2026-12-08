$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')
function Git-Checked {
    $result = & git @args
    if ($LASTEXITCODE -ne 0) { throw "Git command failed: $args" }
    return $result
}
if ((Git-Checked branch --show-current) -ne 'development') { throw 'Development branch required.' }
if ((Git-Checked remote get-url origin) -ne 'https://github.com/MyCouchApp/MyCouch.git') { throw 'Unexpected origin.' }
if (Git-Checked status --porcelain) { throw 'Working tree is not clean.' }
Git-Checked fetch origin development
$installed = Git-Checked rev-parse HEAD
$target = Git-Checked rev-parse refs/remotes/origin/development
Git-Checked merge-base --is-ancestor $installed $target
$changes = @(Git-Checked diff --name-only --no-renames $installed $target)
foreach ($path in $changes) {
    if ($path -match '(?i)(^|/)(start\.ps1|start-mycouch\.ps1|\.env(?:\..*)?|\.pla-secret|\.mycouch-secret|.*\.db(?:-.*)?|PlexSnapshot|data|\.venv|backups)(/|$)') {
        throw "Protected path changed: $path"
    }
}
[pscustomobject]@{
    Installed = $installed
    Available = $target
    UpdateAvailable = ($installed -ne $target)
    ChangedFiles = $changes
} | ConvertTo-Json -Depth 3
