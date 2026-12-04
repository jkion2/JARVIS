# Tell JARVIS (on the laptop) that the PC woke, was signed in to, or was unlocked, so it can
# greet sir. Run by the "JARVIS presence" scheduled tasks (see install-presence.ps1).
param([Parameter(Mandatory)][ValidateSet("resume", "logon", "unlock")][string]$Event)

$dir = Join-Path $env:USERPROFILE ".jarvis"
$log = Join-Path $dir "presence.log"
$token = (Get-Content (Join-Path $dir "hub-token") -Raw).Trim()
$url = (Get-Content (Join-Path $dir "hub-url") -Raw).Trim().TrimEnd("/") + "/hub/api/presence"

# Right after waking, the network takes a few seconds to come back: keep trying for a minute.
$deadline = (Get-Date).AddSeconds(60)
while ($true) {
    try {
        $r = Invoke-RestMethod -Method Post -Uri $url -TimeoutSec 10 -ContentType "application/json" `
            -Headers @{ Authorization = "Bearer $token" } -Body (@{ event = $Event } | ConvertTo-Json)
        "$(Get-Date -Format s) $Event -> greeted=$($r.greeted)" | Add-Content $log
        break
    } catch {
        if ((Get-Date) -gt $deadline) {
            "$(Get-Date -Format s) $Event -> failed: $($_.Exception.Message)" | Add-Content $log
            break
        }
        Start-Sleep -Seconds 3
    }
}
