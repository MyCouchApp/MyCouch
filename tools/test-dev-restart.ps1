$ErrorActionPreference = 'Stop'
$task = 'MyCouchDev'
$url = 'http://127.0.0.1:8090/'
function Wait-Listener([bool]$Expected) {
    for ($i = 0; $i -lt 30; $i++) {
        $listening = [bool](Get-NetTCPConnection -LocalPort 8090 -State Listen -ErrorAction SilentlyContinue)
        if ($listening -eq $Expected) { return }
        Start-Sleep -Seconds 2
    }
    throw "Port 8090 did not reach expected listening state: $Expected"
}
try {
    Stop-ScheduledTask -TaskName $task
    Wait-Listener $false
    Write-Output 'Shutdown verified.'
} finally {
    Start-ScheduledTask -TaskName $task
}
Wait-Listener $true
for ($i = 0; $i -lt 30; $i++) {
    try {
        $response = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 5
        if ($response.StatusCode -eq 200) {
            Write-Output 'HTTP readiness: PASS'
            exit 0
        }
    } catch { }
    Start-Sleep -Seconds 2
}
throw 'HTTP readiness check failed.'
