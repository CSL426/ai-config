# End-to-end feature checks against a real acg executable on Windows, the
# counterpart of e2e-features.sh. Every scenario gets its own scratch home,
# state, config and data repository, so the machine's own ~/.claude and data
# repo are never touched.
# Task Scheduler is machine-wide and cannot be redirected to a scratch home:
# the scenarios that create real tasks (repos add, keepalive) run only in CI or
# with -WithScheduler, refuse to run when a task of the same name already
# exists, and delete what they created even when a check fails.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File scripts\e2e-features.ps1 -Acg <acg exe> [-WithScheduler]
# Keep this file ASCII, like install.ps1.
param(
    [Parameter(Mandatory)][string]$Acg,
    [switch]$WithScheduler
)
# Continue, not Stop: Windows PowerShell turns a native command's redirected
# stderr into an error record, and a command expected to fail would end the run
$ErrorActionPreference = 'Continue'
$Acg = (Resolve-Path $Acg).Path
# The launcher finds its versions under USERPROFILE, which the scenarios replace
if (-not $env:AI_CONFIG_SHARE_DIR) {
    $env:AI_CONFIG_SHARE_DIR = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.local\share\ai-config'
}
$UseScheduler = $WithScheduler -or ($env:GITHUB_ACTIONS -eq 'true')
$Cross = [string][char]0x2717
# RUNNER_TEMP has no 8.3 short names, which acg would resolve to long ones
$TempBase = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { $env:TEMP }
$Root = Join-Path $TempBase ('acg-features-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Path $Root | Out-Null

$env:AI_CONFIG_NO_PLUGIN = '1'; $env:AI_CONFIG_NO_UPDATE_CHECK = '1'; $env:AI_CONFIG_NO_AUTOPUSH = '1'
$env:AI_CONFIG_SKIP_COMPLETION = '1'; $env:AI_CONFIG_SKIP_PATH_UPDATE = '1'; $env:AI_CONFIG_NO_SHORTCUT = '1'
$env:GIT_CONFIG_NOSYSTEM = '1'; $env:GIT_TERMINAL_PROMPT = '0'
Remove-Item Env:\AI_CONFIG_REPO -ErrorAction SilentlyContinue

$script:Fails = 0
function Check([string]$Name, [scriptblock]$Test) {
    $ok = $false
    try { $ok = [bool](& $Test) } catch { Write-Host "    ($($_.Exception.Message))" }
    if ($ok) { Write-Host "PASS $Name" } else { Write-Host "FAIL $Name"; $script:Fails++ }
}
function Write-Utf8([string]$Path, [string]$Text) {
    # Set-Content and Out-File write a BOM or UTF-16 in Windows PowerShell
    [IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding $false))
}
function Read-Utf8([string]$Path) {
    if (-not (Test-Path $Path)) { return '' }
    return [IO.File]::ReadAllText($Path, [Text.Encoding]::UTF8)
}
function Use-Home([string]$Machine) {
    $m = Join-Path $Root $Machine
    $env:HOME = "$m\home"; $env:USERPROFILE = "$m\home"
    $env:XDG_STATE_HOME = "$m\state"; $env:XDG_CONFIG_HOME = "$m\config"
    $env:AI_CONFIG_REPO = "$m\data"
    # acg reads its config.json from APPDATA on Windows
    $env:APPDATA = "$m\appdata"
}
# git output only; its progress and hints on stderr are dropped
function G { $out = & git @args 2>$null; $out }
function New-Repo([string]$Path, [string]$Name) {
    G init -q $Path | Out-Null
    G -C $Path symbolic-ref HEAD refs/heads/main | Out-Null
    G -C $Path config user.name $Name | Out-Null
    G -C $Path config user.email "$Name@example.invalid" | Out-Null
}
function New-Machine([string]$Machine) {
    $m = Join-Path $Root $Machine
    New-Item -ItemType Directory -Force -Path "$m\home\.claude", "$m\state", "$m\config", "$m\data\claude" | Out-Null
    Use-Home 'setup'
    New-Repo "$m\data" 'e2e'
}
# Runs acg as one machine with stdin closed; output goes to
# <root>\<machine>-<log>.log. Returns the exit code. A Process object, not
# `& $Acg`: acg writes UTF-8, and PowerShell would decode its output in the
# console code page and lose the failure mark.
function Invoke-Acg([string]$Machine, [string]$Log, [string[]]$ArgList) {
    Use-Home $Machine
    $utf8 = New-Object System.Text.UTF8Encoding $false
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $Acg
    $info.Arguments = (@($ArgList | ForEach-Object { '"' + $_ + '"' }) -join ' ')
    $info.UseShellExecute = $false
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true; $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = $utf8; $info.StandardErrorEncoding = $utf8
    $process = [Diagnostics.Process]::Start($info)
    $process.StandardInput.Close()
    $stderr = $process.StandardError.ReadToEndAsync()
    $stdout = $process.StandardOutput.ReadToEnd()
    $process.WaitForExit()
    [IO.File]::WriteAllText((Join-Path $Root "$Machine-$Log.log"), $stdout + $stderr.Result, $utf8)
    Use-Home 'setup'
    return $process.ExitCode
}
function Task-Exists([string]$Name) {
    & schtasks /Query /TN $Name 2>$null | Out-Null
    return $LASTEXITCODE -eq 0
}
# HHMM of every daily claude keepalive task: names are \acg keepalive HHMM
function Keepalive-Times {
    $rows = & schtasks /Query /FO CSV /NH 2>$null
    $times = @()
    if (-not $rows) { return ,$times }
    foreach ($row in @($rows | ConvertFrom-Csv -Header 'TaskName', 'Next', 'Status')) {
        if ($row.TaskName -and ($row.TaskName.TrimStart('\') -match '^acg keepalive (\d{4})$')) {
            $times += $Matches[1]
        }
    }
    return ,$times
}

New-Item -ItemType Directory -Force -Path "$Root\setup\home", "$Root\setup\state", "$Root\setup\config" | Out-Null
Use-Home 'setup'
$NightlyTask = 'acg memory autopush'
$NightlyExisted = Task-Exists $NightlyTask

try {
# --- 1. repos sync between two machines -------------------------------
Write-Host '== repos sync'
New-Machine 'a'; New-Machine 'b'
$Remote = "$Root\remote.git"
G init -q --bare $Remote | Out-Null
G "--git-dir=$Remote" symbolic-ref HEAD refs/heads/main | Out-Null
$WorkA = "$Root\a\work"; $WorkB = "$Root\b\work"
New-Repo $WorkA 'a'
Write-Utf8 "$WorkA\notes.txt" "line one`n"
G -C $WorkA add notes.txt | Out-Null
G -C $WorkA commit -q -m first | Out-Null
G -C $WorkA remote add origin $Remote | Out-Null
G -C $WorkA push -q -u origin main | Out-Null
G clone -q $Remote $WorkB | Out-Null
G -C $WorkB config user.name b | Out-Null
G -C $WorkB config user.email b@example.invalid | Out-Null

foreach ($m in @('a', 'b')) {
    $work = "$Root\$m\work"; $list = "$Root\$m\state\acg\repos.json"
    if ($UseScheduler -and -not $NightlyExisted) {
        $rc = Invoke-Acg $m 'add' @('repos', 'add', $work)
        if ($rc -eq 0) {
            Write-Host "PASS repos add registers the clone on $m"
        } elseif ((Read-Utf8 $list) -match '[\\/]work"') {
            # The list is saved before the scheduler step; only a scheduler failure is excused
            Write-Host "NOTE repos add on $m saved the list but could not schedule the nightly run (see $Root\$m-add.log)"
        } else {
            Write-Host "FAIL repos add registers the clone on $m (see $Root\$m-add.log)"; $script:Fails++
        }
    } else {
        # 'repos add' would replace the machine's real nightly task
        Write-Host "NOTE not running repos add on $m (no -WithScheduler, or '$NightlyTask' already exists); writing $list directly"
    }
    if (-not (Test-Path $list)) {
        New-Item -ItemType Directory -Force -Path (Split-Path $list) | Out-Null
        Write-Utf8 $list ('["' + ($work -replace '\\', '\\') + '"]')
    }
    Check "repos.json on $m lists the clone" {
        # Windows PowerShell emits a parsed JSON array as one object; enumerate it
        $listed = @(ConvertFrom-Json -InputObject (Read-Utf8 $list) | ForEach-Object { $_ })
        $listed.Count -eq 1 -and (Split-Path -Leaf $listed[0]) -eq 'work' -and (Split-Path -Leaf (Split-Path $listed[0])) -eq $m
    }
}

Write-Utf8 "$WorkA\notes.txt" "line one`nline two from a`n"
$rc = Invoke-Acg 'a' 'sync1' @('repos', 'sync')
Check 'sync on a exits 0 after a local edit' { $rc -eq 0 }
Check 'the edit from a reached the remote' { (G "--git-dir=$Remote" show main:notes.txt) -contains 'line two from a' }
Check 'a has nothing left uncommitted' { -not (G -C $WorkA status --porcelain) }
$rc = Invoke-Acg 'b' 'sync1' @('repos', 'sync')
Check 'sync on b exits 0' { $rc -eq 0 }
Check 'b sees the edit from a' { (Read-Utf8 "$WorkB\notes.txt") -match 'line two from a' }

Write-Utf8 "$WorkA\notes.txt" "line one (a)`nline two from a`n"
Write-Utf8 "$WorkB\notes.txt" "line one (b)`nline two from a`n"
$rc = Invoke-Acg 'a' 'sync2' @('repos', 'sync')
Check "a pushes its side of the conflict" { $rc -eq 0 -and ((G "--git-dir=$Remote" show main:notes.txt) -contains 'line one (a)') }
$rc = Invoke-Acg 'b' 'sync2' @('repos', 'sync')
$GitDirB = "$(G -C $WorkB rev-parse --absolute-git-dir)"
$Tip = "$(G "--git-dir=$Remote" rev-parse main)"
Check 'conflicting sync on b exits non-zero' { $rc -ne 0 }
Check 'b keeps its edit as the sync commit' {
    ("$(G -C $WorkB log -1 '--format=%s')" -like 'chore: acg repos sync*') -and ((G -C $WorkB show HEAD:notes.txt) -contains 'line one (b)')
}
Check 'b is exactly one commit the remote lacks' { "$(G -C $WorkB rev-list --count "$Tip..HEAD")" -eq '1' }
Check 'no rebase left in progress on b' { -not (Test-Path "$GitDirB\rebase-merge") -and -not (Test-Path "$GitDirB\rebase-apply") }
Check 'b working tree is clean' { -not (G -C $WorkB status --porcelain) }
Check "the remote still has a's side" { (G "--git-dir=$Remote" show main:notes.txt) -contains 'line one (a)' }
Invoke-Acg 'b' 'list' @('repos', 'list') | Out-Null
Check 'repos list on b marks the clone failed' {
    @(Get-Content "$Root\b-list.log" -Encoding UTF8 | Where-Object { $_.Contains($Cross) -and $_ -match '[\\/]b[\\/]work' }).Count -eq 1
}
Check 'repos-last.json on b records ok false' {
    $last = Get-Content "$Root\b\state\acg\repos-last.json" -Raw -Encoding UTF8 | ConvertFrom-Json
    $entries = @($last.PSObject.Properties | Where-Object { $_.Name -match '[\\/]b[\\/]work$' })
    $entries.Count -eq 1 -and $entries[0].Value.ok -eq $false
}

# --- 2. the herdr hook stays on the machine that installed it ---------
Write-Host '== herdr hook stays local'
New-Machine 'h'
$Live = "$Root\h\home\.claude\settings.json"; $Stored = "$Root\h\data\claude\settings.json"
$herdr = ("$Root\h\home\.claude\hooks\herdr-agent-state.sh" -replace '\\', '/')
Write-Utf8 $Live (@'
{
  "theme": "dark",
  "hooks": {
    "SessionStart": [
      {"matcher": "^(startup|resume|clear|compact|fork)$",
       "hooks": [{"type": "command", "command": "bash 'HERDR' session", "timeout": 10}]},
      {"hooks": [{"type": "command", "command": "echo e2e-shared", "timeout": 5}]}
    ]
  }
}
'@).Replace('HERDR', $herdr)
$rc = Invoke-Acg 'h' 'init' @('init', 'claude')
Check 'init claude exits 0' { $rc -eq 0 }
Check 'gathered settings keep the ordinary setting' { (Get-Content $Stored -Raw -Encoding UTF8 | ConvertFrom-Json).theme -eq 'dark' }
Check 'gathered settings keep the shared hook' { (Read-Utf8 $Stored).Contains('echo e2e-shared') }
Check 'gathered settings leave the herdr hook out' { (Test-Path $Stored) -and -not (Read-Utf8 $Stored).Contains('herdr-agent-state.sh') }
# Change a value on the database side, so a skipped write cannot pass.
# Edited as text: ConvertTo-Json in Windows PowerShell can mangle arrays
$text = Read-Utf8 $Stored
Write-Utf8 $Stored ([regex]::Replace($text, '"theme":\s*"dark"', '"theme": "light"'))
Check 'the database value was changed for the apply check' { (Get-Content $Stored -Raw -Encoding UTF8 | ConvertFrom-Json).theme -eq 'light' }
$rc = Invoke-Acg 'h' 'apply' @('apply', 'claude', '--category', 'settings', '--yes')
Check 'apply claude --category settings exits 0' { $rc -eq 0 }
Check 'apply wrote the database value' { (Get-Content $Live -Raw -Encoding UTF8 | ConvertFrom-Json).theme -eq 'light' }
Check 'apply kept the herdr hook in the live settings' { (Read-Utf8 $Live).Contains('herdr-agent-state.sh') }
Check 'apply did not duplicate the shared hook' { ([regex]::Matches((Read-Utf8 $Live), 'echo e2e-shared')).Count -eq 1 }

# --- 3. keepalive keeps exactly one task per wanted time --------------
Write-Host '== keepalive scheduled tasks'
$Before = Keepalive-Times
if (-not $UseScheduler) {
    Write-Host 'SKIP keepalive tasks: creates real scheduled tasks; runs in CI or with -WithScheduler'
} elseif ($Before.Count -gt 0) {
    Write-Host "SKIP keepalive tasks: this machine already has acg keepalive tasks ($($Before -join ', '))"
} else {
    New-Machine 'k'
    try {
        $rc = Invoke-Acg 'k' 'enable1' @('keepalive', 'enable', '04:00')
        Check 'keepalive enable 04:00 exits 0' { $rc -eq 0 }
        Check 'one task for 0400' { $t = Keepalive-Times; $t.Count -eq 1 -and $t[0] -eq '0400' }
        $rc = Invoke-Acg 'k' 'enable2' @('keepalive', 'enable', '05:00')
        Check 'keepalive enable 05:00 exits 0' { $rc -eq 0 }
        $After = Keepalive-Times
        Write-Host "    tasks after the second enable: $($After -join ', ')"
        Check 'moving the time leaves exactly one task, for 0500' { $After.Count -eq 1 -and $After[0] -eq '0500' }
        $rc = Invoke-Acg 'k' 'disable' @('keepalive', 'disable')
        Check 'keepalive disable exits 0' { $rc -eq 0 }
        Check 'no keepalive task left after disable' { (Keepalive-Times).Count -eq 0 }
    } finally {
        foreach ($at in @('0400', '0500')) { & schtasks /Delete /F /TN "acg keepalive $at" 2>$null | Out-Null }
    }
}
} finally {
    # repos add installs the nightly task; remove it unless it was there before
    if (-not $NightlyExisted -and (Task-Exists $NightlyTask)) {
        & schtasks /Delete /F /TN $NightlyTask 2>$null | Out-Null
    }
}

Write-Host '== notes site'
New-Item -ItemType Directory -Force -Path "$Root\s\home", "$Root\s\data\claude", "$Root\s\notes" | Out-Null
Write-Utf8 "$Root\s\notes\a.md" "# first note`n`nhello`n"
Use-Home 's'
$rc = Invoke-Acg 's' 'site-add' @('site', 'add', "$Root\s\notes")
Check 'site add exits 0' { $rc -eq 0 }
$rc = Invoke-Acg 's' 'site-build' @('site', 'build', '--out', "$Root\s\site")
Check 'site build exits 0' { $rc -eq 0 }
Check 'the packaged reader is in the site' { (Test-Path "$Root\s\site\index.html") -and (Test-Path "$Root\s\site\assets\*.js") }
Check 'the note is in the site' {
    $pages = @((Read-Utf8 "$Root\s\site\data\index.json" | ConvertFrom-Json).pages)
    $pages.Count -eq 1 -and $pages[0].title -eq 'first note'
}
$rc = Invoke-Acg 's' 'site-publish' @('site', 'publish')
Check 'site publish refuses before setup' { $rc -ne 0 }

Write-Host "RESULT: $script:Fails failure(s)"
if ($script:Fails -eq 0) { Remove-Item -Recurse -Force $Root -ErrorAction SilentlyContinue; exit 0 }
Write-Host "kept $Root"
Get-ChildItem "$Root\*.log" | ForEach-Object { Write-Host "--- $($_.Name)"; Get-Content $_.FullName -Encoding UTF8 }
exit 1
