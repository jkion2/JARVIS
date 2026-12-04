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
    & (Join-Path $repo ".venv\Scripts\python.exe") -c "from jarvis.desktop.__main__ import save_icon; save_icon()"
} finally { Pop-Location }

# A shortcut carrying JARVIS's app ID (the one jarvis.desktop gives its window) is what the
# taskbar groups and pins the window under: JARVIS's icon, and clicking it relaunches JARVIS
# rather than a bare Python.
Add-Type @"
using System; using System.Runtime.InteropServices;
public static class JarvisShortcut {
  [ComImport, Guid("00021401-0000-0000-C000-000000000046")] class ShellLink {}
  [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("0000010b-0000-0000-C000-000000000046")]
  interface IPersistFile { void GetClassID(out Guid c); [PreserveSig] int IsDirty();
    void Load([MarshalAs(UnmanagedType.LPWStr)] string f, uint m);
    void Save([MarshalAs(UnmanagedType.LPWStr)] string f, bool r);
    void SaveCompleted([MarshalAs(UnmanagedType.LPWStr)] string f); void GetCurFile(out IntPtr f); }
  [StructLayout(LayoutKind.Sequential, Pack = 4)] struct PropertyKey { public Guid fmtid; public uint pid; }
  [StructLayout(LayoutKind.Sequential)] struct PropVariant { public ushort vt, r1, r2, r3; public IntPtr p; public IntPtr p2; }
  [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99")]
  interface IPropertyStore { void GetCount(out uint c); void GetAt(uint i, out PropertyKey k);
    void GetValue(ref PropertyKey k, out PropVariant v); void SetValue(ref PropertyKey k, ref PropVariant v); void Commit(); }
  public static void SetAppId(string path, string appId) {
    var link = new ShellLink();
    ((IPersistFile)link).Load(path, 2);
    var key = new PropertyKey { fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), pid = 5 };
    var value = new PropVariant { vt = 31, p = Marshal.StringToCoTaskMemUni(appId) };  // VT_LPWSTR
    try { var store = (IPropertyStore)link; store.SetValue(ref key, ref value); store.Commit(); }
    finally { Marshal.FreeCoTaskMem(value.p); }
    ((IPersistFile)link).Save(path, true);
    Marshal.ReleaseComObject(link);
  }
}
"@

$shell = New-Object -ComObject WScript.Shell
function New-JarvisShortcut([string]$Path, [string]$Arguments) {
    $lnk = $shell.CreateShortcut($Path)
    $lnk.TargetPath = $pythonw
    $lnk.Arguments = $Arguments
    $lnk.WorkingDirectory = "$repo"
    $lnk.IconLocation = "$icon,0"
    $lnk.Description = "JARVIS"
    $lnk.Save()
    [JarvisShortcut]::SetAppId($Path, "JARVIS.Hub")  # = APP_ID in jarvis/desktop/__main__.py
    "Shortcut: $Path"
}
New-JarvisShortcut (Join-Path ([Environment]::GetFolderPath("Programs")) "JARVIS.lnk") "-m jarvis.desktop"
# At sign-in it waits in the tray; the greeting brings the window up.
New-JarvisShortcut (Join-Path ([Environment]::GetFolderPath("Startup")) "JARVIS.lnk") "-m jarvis.desktop --tray"

# Restart JARVIS if it's already running, so it picks up this version.
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' or Name='python.exe'" |
    Where-Object { $_.CommandLine -match "-m jarvis\.desktop" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Milliseconds 500
Start-Process $pythonw -ArgumentList "-m", "jarvis.desktop" -WorkingDirectory $repo
"Done. JARVIS is open; pin it from the taskbar if you like."
