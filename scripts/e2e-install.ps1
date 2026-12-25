# End-to-end check of the onedir + launcher layout on Windows, the
# counterpart of e2e-install.sh. Everything happens under a scratch directory
# with USERPROFILE pointed at it, so the machine's own install, PATH, profile
# and ~/.claude are never touched. CI runs it with -NoGui; on a real machine
# run it without, and it also opens and closes the desktop window a few times.
# Needs network: it downgrades to the previous release and back.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File scripts\e2e-install.ps1 `
#          -Archive <zip> -Launcher <launcher exe> -Portable <acg.exe> -Installer install.ps1 [-NoGui]
# Keep this file ASCII, like install.ps1.
param(
    [Parameter(Mandatory)][string]$Archive,
    [Parameter(Mandatory)][string]$Launcher,
    [Parameter(Mandatory)][string]$Portable,
    [Parameter(Mandatory)][string]$Installer,
    [switch]$NoGui
)
# Continue, not Stop: Windows PowerShell turns a native command's redirected
# stderr into an error record, and a command expected to fail would end the run
$ErrorActionPreference = 'Continue'
$Archive = (Resolve-Path $Archive).Path; $Launcher = (Resolve-Path $Launcher).Path
$Portable = (Resolve-Path $Portable).Path; $Installer = (Resolve-Path $Installer).Path
$Real = [Environment]::GetFolderPath('UserProfile')
$Root = Join-Path $env:TEMP ('acg-e2e-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Path $Root | Out-Null
$script:Fails = 0
function Check([string]$Name, [scriptblock]$Test) {
    $ok = $false
    try { $ok = [bool](& $Test) } catch { Write-Host "    ($($_.Exception.Message))" }
    if ($ok) { Write-Host "PASS $Name" } else { Write-Host "FAIL $Name"; $script:Fails++ }
}
function Time-Command([scriptblock]$Block, [int]$Times = 5) {
    $watch = [Diagnostics.Stopwatch]::StartNew()
    for ($i = 0; $i -lt $Times; $i++) { & $Block | Out-Null }
    return [int]($watch.ElapsedMilliseconds / $Times)
}
function Gui-Processes { Get-Process ai-config -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowTitle -like 'acg*' } }

Write-Host "== scratch root $Root"
Copy-Item $Installer "$Root\install.ps1"
$Zip = $Archive; $LauncherFile = $Launcher
$portable = & $Portable --version
Check 'the portable acg.exe runs' { "$portable" -like 'ai-config (acg)*' }

# Scratch home: from here on this process and its children only see it
$FakeHome = Join-Path $Root 'home'
New-Item -ItemType Directory -Force -Path "$Root\data\claude", $FakeHome | Out-Null
$env:USERPROFILE = $FakeHome; $env:HOME = $FakeHome
$env:AI_CONFIG_BIN_DIR = "$FakeHome\.local\bin"; $env:AI_CONFIG_SHARE_DIR = "$FakeHome\.local\share\ai-config"
$env:AI_CONFIG_REPO = "$Root\data"
$env:AI_CONFIG_NO_PLUGIN = '1'; $env:AI_CONFIG_SKIP_PATH_UPDATE = '1'; $env:AI_CONFIG_SKIP_COMPLETION = '1'
$env:AI_CONFIG_NO_SHORTCUT = '1'; $env:AI_CONFIG_NO_UPDATE_CHECK = '1'
$Bin = $env:AI_CONFIG_BIN_DIR; $Versions = "$env:AI_CONFIG_SHARE_DIR\versions"; $Entry = "$Bin\ai-config.exe"

Write-Host '== fresh install from the zip'
$env:AI_CONFIG_BINARY_PATH = $Zip; $env:AI_CONFIG_LAUNCHER_PATH = $LauncherFile
$watch = [Diagnostics.Stopwatch]::StartNew()
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$Root\install.ps1" *> "$Root\install.log"
Write-Host "    install took $($watch.Elapsed.TotalSeconds.ToString('0.0')) s, exit $LASTEXITCODE"
Check 'install exits 0' { $LASTEXITCODE -eq 0 }
$Active = (Get-Content "$Versions\active" -Raw).Trim()
Check 'versions\active names the build' { $Active -match '^\d+\.\d+\.\d+$' }
Check 'onedir sits in versions\<v>\app' { (Test-Path "$Versions\$Active\app\ai-config.exe") -and (Test-Path "$Versions\$Active\app\_internal") }
Check 'nothing old-style beside app\' { -not (Test-Path "$Versions\$Active\ai-config.exe") }
Check 'PATH entry is the small launcher' { (Get-Item $Entry).Length -lt 4MB }
Check 'launcher hash recorded' { Test-Path "$env:AI_CONFIG_SHARE_DIR\launcher.sha256" }
function Test-HookAnswers {
    '{"session_id":"e2e","cwd":"C:\\","hook_event_name":"Stop"}' | & $Entry __handoff-reminder
    $LASTEXITCODE -eq 0
}
Check 'the version carries acg-hook.exe' { Test-Path "$Versions\$Active\app\acg-hook.exe" }
Check 'a busy hook answers through the launcher' { Test-HookAnswers }

Write-Host '== running through the launcher'
$v = & $Entry --version; Write-Host "    $v"
Check 'acg --version via launcher' { $LASTEXITCODE -eq 0 -and "$v" -like 'ai-config (acg)*' }
& $Entry version | Out-Null; $ok = $LASTEXITCODE
& $Entry definitely-not-a-command *> $null; $bad = $LASTEXITCODE
Check 'exit codes pass through (0 and non-zero)' { $ok -eq 0 -and $bad -ne 0 }
# The active line carries a check mark before the version; its bytes depend on the console code page
Check 'acg versions marks the active one' { @(& $Entry versions 2>&1 | Where-Object { "$_" -match ('^\s*\S+\s+' + [regex]::Escape($Active) + '\s*$') }).Count -eq 1 }
$new = Time-Command { & $Entry --version }
$newHook = Time-Command { & $Entry __handoff-statusline eA== 70 }
$oldExe = Join-Path $Real '.local\bin\ai-config.exe'
$old = if (Test-Path $oldExe) { Time-Command { & $oldExe --version } } else { -1 }
Write-Host "    --version: launcher+onedir $new ms, installed onefile $old ms; statusline $newHook ms"
Check 'launcher+onedir starts faster than the installed onefile' { $old -lt 0 -or $new -lt $old }

if (-not $NoGui) {
Write-Host '== cmd.exe starts'
foreach ($case in @(@{ Name = 'acg (no arguments)'; Args = '' }, @{ Name = 'acg gui'; Args = 'gui' })) {
    Gui-Processes | Stop-Process -Force
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $p = Start-Process cmd.exe -ArgumentList "/c `"$Bin\acg.cmd`" $($case.Args)" -PassThru -WindowStyle Hidden
    $returned = $p.WaitForExit(15000)
    $secs = $watch.Elapsed.TotalSeconds.ToString('0.0')
    Start-Sleep -Seconds 6
    $windows = @(Gui-Processes)
    Check "cmd /c $($case.Name) returns (${secs}s) and a window opens" { $returned -and $windows.Count -ge 1 }
    $windows | Stop-Process -Force
}

Write-Host '== double-click (new console owned by the launcher)'
Gui-Processes | Stop-Process -Force
$p = Start-Process $Entry -PassThru
Start-Sleep -Seconds 8
$windows = @(Gui-Processes)
Check 'double-click opens the window' { $windows.Count -ge 1 }
Add-Type -Namespace E2E -Name Win -MemberDefinition '[DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);'
$consoleVisible = $false
foreach ($proc in Get-Process -Id $p.Id -ErrorAction SilentlyContinue) {
    if ($proc.MainWindowHandle -ne [IntPtr]::Zero) { $consoleVisible = [E2E.Win]::IsWindowVisible($proc.MainWindowHandle) }
}
Check 'the launcher console is hidden while the window is up' { -not $consoleVisible }
$windows | Stop-Process -Force
Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
}

Write-Host '== switching versions'
# Downgrade to the newest other release (through that release's own installer) and back.
# This used to download 1.0.97 to test the onefile-to-onedir migration; every machine has
# migrated and that release was pruned (the Linux script changed the same way in #106).
# Without a token the limit is counted per address, and CI machines share theirs with strangers
$apiHeaders = @{}
if ($env:E2E_GITHUB_TOKEN) { $apiHeaders['Authorization'] = "Bearer $($env:E2E_GITHUB_TOKEN)" }
$releases = Invoke-RestMethod -UseBasicParsing -Headers $apiHeaders -Uri 'https://api.github.com/repos/CSL426/ai-config/releases?per_page=5'
$old = @($releases | ForEach-Object { $_.tag_name -replace '^v', '' } | Where-Object { $_ -ne $Active })[0]
Write-Host "  downgrade target: $old"
# The local build is installed through these for the whole script; the downgrade must download
Remove-Item Env:AI_CONFIG_BINARY_PATH, Env:AI_CONFIG_LAUNCHER_PATH -ErrorAction SilentlyContinue
& $Entry update $old *> "$Root\down.log"
if (-not ((& $Entry --version) -like "*$old*")) {
    # This step downloads that release and CI sometimes drops here: retry this step once
    Start-Sleep -Seconds 15
    & $Entry update $old *> "$Root\down-retry.log"
}
Check "pinned downgrade to the previous release $old succeeds" { (& $Entry --version) -like "*$old*" -and (Get-Content "$Versions\active" -Raw).Trim() -eq $old }
Check 'launcher still on PATH after the switch' { (Get-Item $Entry).Length -lt 4MB }
Check 'a busy hook still answers after going back' { Test-HookAnswers }
# Switch back with this build's code
$env:AI_CONFIG_BINARY_PATH = $Zip; $env:AI_CONFIG_LAUNCHER_PATH = $LauncherFile
& "$Versions\$Active\app\ai-config.exe" update $Active *> "$Root\switch-back.log"
Check "switch back to $Active with the new code" { (Get-Content "$Versions\active" -Raw).Trim() -eq $Active -and (& $Entry --version) -like "*$Active*" -and (Get-Item $Entry).Length -lt 4MB }

# Ctrl+C is not checked here: GenerateConsoleCtrlEvent reached no program on
# the runner or on a real machine, launcher or not. It was verified by a real
# keypress instead (docs/onedir-launcher-plan.md).

Write-Host "RESULT: $script:Fails failure(s); logs in $Root"
Gui-Processes | Stop-Process -Force
if ($script:Fails -eq 0) { Remove-Item -Recurse -Force $Root -ErrorAction SilentlyContinue; exit 0 }
Get-ChildItem "$Root\*.log" | ForEach-Object { Write-Host "--- $($_.Name)"; Get-Content $_.FullName }
exit 1
