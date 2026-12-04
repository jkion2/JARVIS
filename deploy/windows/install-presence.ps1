# One-time setup on the PC (normal PowerShell, not admin): JARVIS greets sir on waking
# the PC, signs in, or unlocks it after JARVIS woke it. Creates three scheduled tasks that
# run presence.ps1 with no window, and stores the hub's address and access code in
# %USERPROFILE%\.jarvis (readable by this Windows account only).
param([string]$HubUrl = "https://alvins-modded-laptop.taild40d21.ts.net:8443")

$ErrorActionPreference = "Stop"
$repo = Resolve-Path (Join-Path $PSScriptRoot "..\..")
$dir = Join-Path $env:USERPROFILE ".jarvis"
New-Item -ItemType Directory -Force $dir | Out-Null

# The access code is the brain API code from JARVIS's .env (never printed).
$line = Get-Content (Join-Path $repo ".env") | Where-Object { $_ -match '^BRAIN_API_TOKEN=' } | Select-Object -First 1
if (-not $line) { throw "BRAIN_API_TOKEN is missing from $repo\.env" }
$tokenFile = Join-Path $dir "hub-token"
Set-Content $tokenFile ($line -replace '^BRAIN_API_TOKEN=', '').Trim().Trim('"') -NoNewline
Set-Content (Join-Path $dir "hub-url") $HubUrl -NoNewline
icacls $tokenFile /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null

$script = Join-Path $repo "deploy\windows\presence.ps1"
function New-PresenceAction([string]$Event) {
    New-ScheduledTaskAction -Execute "conhost.exe" `
        -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$script`" -Event $Event"
}
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -MultipleInstances IgnoreNew

# Signed in (after a boot or a sign-out).
$logon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME

# Unlocked (state change 8 = session unlock).
$cls = Get-CimClass -Namespace Root/Microsoft/Windows/TaskScheduler -ClassName MSFT_TaskSessionStateChangeTrigger
$unlock = New-CimInstance -CimClass $cls -ClientOnly -Property @{ StateChange = 8; UserId = "$env:USERDOMAIN\$env:USERNAME"; Enabled = $true }

# Woke from sleep: the System log's "Power-Troubleshooter" event 1.
$cls = Get-CimClass -Namespace Root/Microsoft/Windows/TaskScheduler -ClassName MSFT_TaskEventTrigger
$query = '<QueryList><Query Id="0" Path="System"><Select Path="System">' +
    "*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1]]" +
    '</Select></Query></QueryList>'
$resume = New-CimInstance -CimClass $cls -ClientOnly -Property @{ Subscription = $query; Enabled = $true }

foreach ($t in @(@("logon", $logon), @("unlock", $unlock), @("resume", $resume))) {
    Register-ScheduledTask -TaskName "JARVIS presence ($($t[0]))" -Action (New-PresenceAction $t[0]) `
        -Trigger $t[1] -Settings $settings -Force | Out-Null
    "Registered: JARVIS presence ($($t[0]))"
}
"Done. Log: $dir\presence.log"

# Open the hub with the access code in the link's #fragment (it's stored by the page, never
# sent over the network in the URL). In Edge: ... menu > Apps > Install JARVIS.
Start-Process "msedge.exe" "$HubUrl/hub/#token=$((Get-Content $tokenFile -Raw).Trim())"
