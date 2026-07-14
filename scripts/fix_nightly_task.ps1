# Elevated fix for HiveMind-NightlySync: make the nightly survive a sleeping laptop.
# Run as Administrator. Writes a result file the caller reads back.
$ErrorActionPreference = 'Stop'
$result = "$env:TEMP\hivemind_fix_nightly_result.txt"
try {
    $t = Get-ScheduledTask -TaskName 'HiveMind-NightlySync' -TaskPath '\HiveMind\'
    $t.Settings.WakeToRun = $true
    $t.Settings.StartWhenAvailable = $true
    $t.Settings.DisallowStartIfOnBatteries = $false
    $t.Settings.StopIfGoingOnBatteries = $false
    Set-ScheduledTask -TaskName 'HiveMind-NightlySync' -TaskPath '\HiveMind\' -Settings $t.Settings | Out-Null

    # Allow wake timers on battery (DC) so WakeToRun fires when unplugged. 1 = Enable.
    powercfg /setdcvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE 1 | Out-Null
    powercfg /setactive SCHEME_CURRENT | Out-Null

    $v = (Get-ScheduledTask -TaskName 'HiveMind-NightlySync' -TaskPath '\HiveMind\').Settings
    $dc = (powercfg /query SCHEME_CURRENT SUB_SLEEP RTCWAKE | Select-String 'Current DC Power Setting').ToString()
    @(
        "OK"
        "WakeToRun=$($v.WakeToRun)"
        "StartWhenAvailable=$($v.StartWhenAvailable)"
        "DisallowStartIfOnBatteries=$($v.DisallowStartIfOnBatteries)"
        "StopIfGoingOnBatteries=$($v.StopIfGoingOnBatteries)"
        $dc.Trim()
    ) | Set-Content -Path $result -Encoding utf8
} catch {
    "FAIL: $($_.Exception.Message)" | Set-Content -Path $result -Encoding utf8
}
