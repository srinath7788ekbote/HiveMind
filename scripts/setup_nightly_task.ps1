# Register (or re-register) the HiveMind-NightlySync scheduled task.
#
# Idempotent: re-running always converges on the same task definition, so
# this is the canonical setup path after a machine rebuild. It bakes in
# the wake-from-sleep settings that fix_nightly_task.ps1 used to patch
# onto an existing task:
#   WakeToRun, StartWhenAvailable, run on battery, don't stop on battery,
#   plus wake timers while on battery (powercfg).
#
# Replacing the existing task and the powercfg step both need elevation,
# so when run unelevated the script relaunches itself with a UAC prompt
# and reports the result back (same pattern as fix_nightly_task.ps1).
#
# The repo path is derived from this script's location (no hardcoded
# user profile), and the task runs sync_kb_nightly.bat which cd's to its
# own directory — the whole chain survives a rebuild under any path.
#
# Usage (from the repo root):
#   make nightly-setup
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\setup_nightly_task.ps1 -Time 02:30

param(
    [string]$Time = "01:00",
    [switch]$Elevated   # internal: set on the relaunched elevated instance
)

$ErrorActionPreference = 'Stop'
$resultFile = Join-Path $env:TEMP 'hivemind_nightly_setup_result.txt'

$isAdmin = ([Security.Principal.WindowsPrincipal] `
    [Security.Principal.WindowsIdentity]::GetCurrent()
    ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

if (-not $isAdmin) {
    # Relaunch elevated; the elevated instance writes $resultFile.
    Remove-Item $resultFile -ErrorAction SilentlyContinue
    Write-Host "Requesting elevation (task registration + wake timers need admin)..."
    $args = @('-NoProfile', '-ExecutionPolicy', 'Bypass',
              '-File', "`"$PSCommandPath`"", '-Time', $Time, '-Elevated')
    try {
        $p = Start-Process powershell -Verb RunAs -ArgumentList $args -Wait -PassThru
    } catch {
        Write-Error "Elevation declined - nightly task NOT configured. Re-run as Administrator."
        exit 1
    }
    if (Test-Path $resultFile) {
        Get-Content $resultFile | Write-Host
        if ((Get-Content $resultFile -TotalCount 1) -eq 'OK') { exit 0 }
        exit 1
    }
    Write-Error "No result written (exit $($p.ExitCode)) - nightly task may not be configured."
    exit 1
}

try {
    $repoRoot = Split-Path -Parent $PSScriptRoot
    $bat = Join-Path $repoRoot 'sync_kb_nightly.bat'
    if (-not (Test-Path $bat)) { throw "sync_kb_nightly.bat not found at $bat" }

    $action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$bat`""
    $trigger = New-ScheduledTaskTrigger -Daily -At $Time
    $settings = New-ScheduledTaskSettingsSet `
        -WakeToRun `
        -StartWhenAvailable `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Hours 4)

    Register-ScheduledTask `
        -TaskName 'HiveMind-NightlySync' `
        -TaskPath '\HiveMind\' `
        -Action $action `
        -Trigger $trigger `
        -Settings $settings `
        -Description 'HiveMind nightly: rotate branches, sync KB, HTI index, memory GC' `
        -Force | Out-Null

    # Allow wake timers while on battery so WakeToRun fires unplugged. 1 = Enable.
    powercfg /setdcvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE 1 | Out-Null
    powercfg /setactive SCHEME_CURRENT | Out-Null

    $s = (Get-ScheduledTask -TaskName 'HiveMind-NightlySync' -TaskPath '\HiveMind\').Settings
    @(
        'OK'
        "Registered \HiveMind\HiveMind-NightlySync (daily at $Time)"
        "  Runs: $bat"
        "  WakeToRun=$($s.WakeToRun) StartWhenAvailable=$($s.StartWhenAvailable)"
        "  DisallowStartIfOnBatteries=$($s.DisallowStartIfOnBatteries) StopIfGoingOnBatteries=$($s.StopIfGoingOnBatteries)"
        "  Wake timers on battery: enabled"
    ) | Set-Content -Path $resultFile -Encoding utf8
} catch {
    "FAIL: $($_.Exception.Message)" | Set-Content -Path $resultFile -Encoding utf8
    exit 1
}

if ($Elevated) { exit 0 }
Get-Content $resultFile | Write-Host
