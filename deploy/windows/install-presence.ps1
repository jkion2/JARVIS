# One-time setup on the PC (normal PowerShell, not admin):
#  - JARVIS greets sir on waking the PC, signing in, or unlocking it after JARVIS woke it:
#    three scheduled tasks run presence.ps1 with no window.
#  - The JARVIS app (jarvis.desktop): a Start menu entry, and it starts in the tray at sign-in.
# The hub's address and access code go in %USERPROFILE%\.jarvis (this Windows account only).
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
"Presence log: $dir\presence.log"

# --- the JARVIS app ----------------------------------------------------------------------
Push-Location $repo
try {
    uv sync --frozen --quiet  # the window's libraries (the "desktop" group)
    if ($LASTEXITCODE -ne 0) { throw "uv sync failed" }
    $pythonw = Join-Path $repo ".venv\Scripts\pythonw.exe"
    $icon = Join-Path $dir "jarvis.ico"
    & (Join-Path $repo ".venv\Scripts\python.exe") -c "from jarvis.desktop.__main__ import make_icon; make_icon().save(r'$icon', sizes=[(16, 16), (32, 32), (48, 48), (256, 256)])"
} finally { Pop-Location }

$shell = New-Object -ComObject WScript.Shell
function New-JarvisShortcut([string]$Path, [string]$Arguments) {
    $lnk = $shell.CreateShortcut($Path)
    $lnk.TargetPath = $pythonw
    $lnk.Arguments = $Arguments
    $lnk.WorkingDirectory = "$repo"
    $lnk.IconLocation = "$icon,0"
    $lnk.Description = "JARVIS"
    $lnk.Save()
    "Shortcut: $Path"
}
New-JarvisShortcut (Join-Path ([Environment]::GetFolderPath("Programs")) "JARVIS.lnk") "-m jarvis.desktop"
# At sign-in it waits in the tray; the greeting brings the window up.
New-JarvisShortcut (Join-Path ([Environment]::GetFolderPath("Startup")) "JARVIS.lnk") "-m jarvis.desktop --tray"

Start-Process $pythonw -ArgumentList "-m", "jarvis.desktop" -WorkingDirectory $repo
"Done. JARVIS is open; pin it from the taskbar if you like."
