# Tests of the streaming host functions in common\mqtt_publish.ps1: the client count from the lines of
# a Sunshine log (Update-SteamStreamClients), following a log that grows and is rotated
# (Update-SteamStreamWatch), and the log path from sunshine.conf (New-SteamStreamHost).
# Plain Windows PowerShell 5.1, no test module: run it with
#   powershell -NoProfile -ExecutionPolicy Bypass -File windows\tests\Stream.Tests.ps1
# Exit code 0 when all tests pass, 1 otherwise. Works in a temporary folder only.
# The log lines have the exact form of Sunshine's log, but made up: no address, path or ID of a real one.
# ASCII only in this file (Windows PowerShell 5.1 reads .ps1 without BOM as ANSI).
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot '..\common\mqtt_publish.ps1')

$script:failed = 0
$script:passed = 0

function Assert-Equal($Expected, $Actual, [string]$Name) {
    if ("$Expected" -ceq "$Actual") {
        $script:passed++
    } else {
        $script:failed++
        Write-Output "FAIL: $Name (expected '$Expected', got '$Actual')"
    }
}

# Sample lines, in the form Sunshine writes them
$L = @{
    Version      = '[2026-01-02 19:50:29.681]: Info: Sunshine version: 2026.101.120000 commit: 0123abcd'
    Other        = '[2026-01-02 19:57:43.340]: Info: Trying to apply display device settings. API is available: true'
    Session1     = '[2026-01-02 19:57:49.586]: Info: New streaming session started [active sessions: 1]'
    Session2     = '[2026-01-02 19:57:52.100]: Info: New streaming session started [active sessions: 2]'
    Connected    = '[2026-01-02 19:57:50.807]: Info: CLIENT CONNECTED'
    Disconnected = '[2026-01-02 19:58:16.454]: Info: CLIENT DISCONNECTED'
    Teardown     = '[2026-01-02 19:58:16.468]: Info: Starting async encoder teardown'
    Warning      = '[2026-01-02 19:58:16.506]: Warning: ControllerNumber [0] not allocated'
    Json         = '  "device_prep": "EnsureOnlyDisplay",'
    Quoted       = '[2026-01-02 19:57:49.218]: Info: Executing Do Cmd: [cmd /c echo CLIENT CONNECTED]'
    Interrupt    = '[2026-01-02 20:38:00.787]: Info: Interrupt handler called'
}

# --- Update-SteamStreamClients ------------------------------------------------------------------

Assert-Equal 0 (Update-SteamStreamClients 0 @()) 'no lines'
Assert-Equal 0 (Update-SteamStreamClients 0 @($L.Version, $L.Other, $L.Json, $L.Warning)) 'other lines do not count'
Assert-Equal 1 (Update-SteamStreamClients 0 @($L.Session1, $L.Other, $L.Connected)) 'connect'
Assert-Equal 0 (Update-SteamStreamClients 1 @($L.Warning, $L.Disconnected, $L.Teardown)) 'disconnect'
Assert-Equal 1 (Update-SteamStreamClients 0 @($L.Session1, $L.Connected, $L.Disconnected, $L.Session1, $L.Connected)) 'resume after a disconnect'
Assert-Equal 0 (Update-SteamStreamClients 0 @($L.Disconnected, $L.Disconnected)) 'never below 0'
Assert-Equal 1 (Update-SteamStreamClients 0 @($L.Disconnected, $L.Session1, $L.Connected)) 'a disconnect at 0 does not swallow a later connect'
Assert-Equal 0 (Update-SteamStreamClients -3 @()) 'a negative start counts as 0'
# A session that ended without DISCONNECTED (the host stopped during it): the next session line says
# 1 session, the new one, so no other client is connected before its CLIENT CONNECTED
Assert-Equal 1 (Update-SteamStreamClients 0 @($L.Session1, $L.Connected, $L.Interrupt, $L.Session1, $L.Connected)) 'active sessions takes back a client without DISCONNECTED'
Assert-Equal 1 (Update-SteamStreamClients 5 @($L.Session1, $L.Connected)) 'active sessions lowers a count that ran away'
# Two clients: the session lines may come before both connects; the count is never lowered below
# what is connected
Assert-Equal 2 (Update-SteamStreamClients 0 @($L.Session1, $L.Connected, $L.Session2, $L.Connected)) 'two clients'
Assert-Equal 2 (Update-SteamStreamClients 0 @($L.Session1, $L.Session2, $L.Connected, $L.Connected)) 'two clients, sessions first'
Assert-Equal 1 (Update-SteamStreamClients 0 @($L.Session1, $L.Connected, $L.Session2, $L.Connected, $L.Disconnected)) 'two clients, one leaves'
Assert-Equal 0 (Update-SteamStreamClients 0 @($L.Session1)) 'a session without its connect yet'
Assert-Equal 0 (Update-SteamStreamClients 0 @($L.Quoted)) 'the words inside another line do not count'
Assert-Equal 0 (Update-SteamStreamClients 0 @('CLIENT CONNECTED', '[x] CLIENT CONNECTED')) 'lines without the time stamp do not count'
Assert-Equal 1 (Update-SteamStreamClients 0 @($L.Connected + "`r")) 'a line with CR'
Assert-Equal 0 (Update-SteamStreamClients 0 @($L.Connected.ToLowerInvariant())) 'lower case does not count'
Assert-Equal 1 (Update-SteamStreamClients 0 ([string[]]@($L.Connected))) 'a single line'

# --- Update-SteamStreamWatch ---------------------------------------------------------------------

$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ('se-stream-test-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tmp | Out-Null
$utf8 = New-Object System.Text.UTF8Encoding($false)
function Add-Log([string]$Path, [string[]]$Lines, [switch]$NoNewLine) {
    $text = ($Lines -join "`r`n")
    if (-not $NoNewLine) { $text += "`r`n" }
    [System.IO.File]::AppendAllText($Path, $text, $utf8)
}
try {
    $log = Join-Path $tmp 'sunshine.log'
    $w = New-SteamStreamWatch ([pscustomobject]@{ Host = 'sunshine'; LogPath = $log; Process = ''; Source = 'service' })

    Assert-Equal $false (Update-SteamStreamWatch $w) 'no log: no change'
    Assert-Equal 0 $w.Clients 'no log: 0'

    Add-Log $log @($L.Version, $L.Other, $L.Session1, $L.Connected)
    Assert-Equal $true (Update-SteamStreamWatch $w) 'first read: changed'
    Assert-Equal 1 $w.Clients 'first read: 1 client'
    Assert-Equal $false (Update-SteamStreamWatch $w) 'unchanged log: no change'

    Add-Log $log @($L.Warning, $L.Other)
    Assert-Equal $false (Update-SteamStreamWatch $w) 'other lines: no change'
    Assert-Equal 1 $w.Clients 'other lines: still 1'

    # A line the host is still writing counts once it is whole
    Add-Log $log @('[2026-01-02 19:58:16.454]: Info: CLIENT DISCON') -NoNewLine
    Assert-Equal $false (Update-SteamStreamWatch $w) 'half a line: no change'
    Add-Log $log @('NECTED')
    Assert-Equal $true (Update-SteamStreamWatch $w) 'line completed: changed'
    Assert-Equal 0 $w.Clients 'disconnect: 0'

    Add-Log $log @($L.Session1, $L.Connected)
    [void](Update-SteamStreamWatch $w)
    Assert-Equal 1 $w.Clients 'resume: 1'

    # The host starts again: sunshine.log becomes sunshine.log.1, a new, shorter log begins
    [System.IO.File]::Move($log, (Join-Path $tmp 'sunshine.log.1'))
    Add-Log $log @('[2026-01-02 21:00:00.001]: Info: Sunshine version: 2026.101.120000 commit: 0123abcd')
    Assert-Equal $true (Update-SteamStreamWatch $w) 'rotated, shorter log: changed'
    Assert-Equal 0 $w.Clients 'rotated, shorter log: counted anew'

    # Again, the new log longer than the old one with a client in it: counted anew, not added up
    $long = @('[2026-01-02 22:00:00.002]: Info: Sunshine version: 2026.101.120000 commit: 0123abcd')
    for ($i = 0; $i -lt 50; $i++) { $long += $L.Other }
    $long += @($L.Session1, $L.Connected)
    [System.IO.File]::Delete((Join-Path $tmp 'sunshine.log.1'))
    [System.IO.File]::Move($log, (Join-Path $tmp 'sunshine.log.1'))
    Add-Log $log $long
    [void](Update-SteamStreamWatch $w)
    Assert-Equal 1 $w.Clients 'rotated, longer log: counted anew'

    # Same first line but shorter than what was read (cut by hand): counted anew
    [System.IO.File]::WriteAllText($log, ($long[0] + "`r`n"), $utf8)
    [void](Update-SteamStreamWatch $w)
    Assert-Equal 0 $w.Clients 'shorter log with the same first line: counted anew'

    # The log is gone: 0
    Add-Log $log @($L.Session1, $L.Connected)
    [void](Update-SteamStreamWatch $w)
    Assert-Equal 1 $w.Clients 'before the log is gone: 1'
    [System.IO.File]::Delete($log)
    Assert-Equal $true (Update-SteamStreamWatch $w) 'log gone: changed'
    Assert-Equal 0 $w.Clients 'log gone: 0'

    # The host's process does not run: 0, also when the log says otherwise
    Add-Log $log @($L.Version, $L.Session1, $L.Connected)
    $w.Process = 'se-no-such-process-' + [guid]::NewGuid().ToString('N').Substring(0, 8)
    [void](Update-SteamStreamWatch $w)
    Assert-Equal 1 $w.Clients 'without -CheckProcess the process is not looked at'
    Assert-Equal $true (Update-SteamStreamWatch $w -CheckProcess) 'process not running: changed'
    Assert-Equal 0 $w.Clients 'process not running: 0'
    $w.Process = ''

    # A log larger than the tail: only its end is read, the cut-off first line is left out
    $big = Join-Path $tmp 'big.log'
    $lines = @($L.Version, $L.Session1, $L.Connected)
    for ($i = 0; $i -lt 40; $i++) { $lines += $L.Other }
    $lines += @($L.Session1, $L.Connected)
    Add-Log $big $lines
    $wb = New-SteamStreamWatch ([pscustomobject]@{ Host = 'sunshine'; LogPath = $big; Process = ''; Source = 'process' })
    [void](Update-SteamStreamWatch $wb -TailBytes 1000)
    Assert-Equal 1 $wb.Clients 'tail of a large log: only its end counts'
    $wb2 = New-SteamStreamWatch ([pscustomobject]@{ Host = 'sunshine'; LogPath = $big; Process = ''; Source = 'process' })
    [void](Update-SteamStreamWatch $wb2)
    Assert-Equal 1 $wb2.Clients 'whole log: the second session line takes back the first client'

    # The cut right at the start of a line keeps that line, a cut inside it leaves it out
    $cut = Join-Path $tmp 'cut.log'
    Add-Log $cut @($L.Version, $L.Other, $L.Connected)
    $n = $L.Connected.Length
    foreach ($case in @(@{ Tail = $n + 2; Want = 1; Name = 'cut after LF' }, @{ Tail = $n + 3; Want = 1; Name = 'cut between CR and LF' },
                        @{ Tail = $n + 1; Want = 0; Name = 'first byte of the line cut off' }, @{ Tail = $n - 5; Want = 0; Name = 'cut inside the line' })) {
        $wc = New-SteamStreamWatch ([pscustomobject]@{ Host = 'sunshine'; LogPath = $cut; Process = ''; Source = 'process' })
        [void](Update-SteamStreamWatch $wc -TailBytes $case.Tail)
        Assert-Equal $case.Want $wc.Clients "tail: $($case.Name)"
    }

    # --- New-SteamStreamHost: the log path ---------------------------------------------------------
    $root = Join-Path $tmp 'host'
    $cfg = Join-Path $root 'config'
    New-Item -ItemType Directory -Path $cfg | Out-Null
    $h = New-SteamStreamHost 'sunshine' $root 'service'
    Assert-Equal ([System.IO.Path]::Combine($cfg, 'sunshine.log')) $h.LogPath 'no sunshine.conf: config\sunshine.log'
    Assert-Equal 'sunshine' $h.Process 'process name sunshine'
    $conf = Join-Path $cfg 'sunshine.conf'
    [System.IO.File]::WriteAllText($conf, "# log_path = commented.log`r`nsunshine_name = test`r`nmin_log_level = info`r`n", $utf8)
    Assert-Equal ([System.IO.Path]::Combine($cfg, 'sunshine.log')) (New-SteamStreamHost 'sunshine' $root 'service').LogPath 'a commented log_path does not count'
    [System.IO.File]::WriteAllText($conf, "sunshine_name = test`r`nlog_path = logs\host.log  `r`n", $utf8)
    Assert-Equal ([System.IO.Path]::Combine($cfg, 'logs\host.log')) (New-SteamStreamHost 'sunshine' $root 'service').LogPath 'a relative log_path is inside the config folder'
    $abs = Join-Path $tmp 'elsewhere\x.log'
    [System.IO.File]::WriteAllText($conf, "log_path = `"$abs`"`n", $utf8)
    Assert-Equal $abs (New-SteamStreamHost 'apollo' $root 'service').LogPath 'an absolute log_path in quotes'
    Assert-Equal 'apollo' (New-SteamStreamHost 'apollo' $root 'service').Host 'host kind'
    Assert-Equal 'apollo' (New-SteamStreamHost 'apollo' $root 'process' 'apollo').Process 'process name given'

    # --- New-SteamStreamHost: the state file, Read-SteamStreamHostId -----------------------------------
    [System.IO.File]::WriteAllText($conf, "sunshine_name = test`r`n", $utf8)
    $statePath = [System.IO.Path]::Combine($cfg, 'sunshine_state.json')
    Assert-Equal $statePath (New-SteamStreamHost 'sunshine' $root 'service').StatePath 'no file_state: config\sunshine_state.json'
    [System.IO.File]::WriteAllText($conf, "# file_state = x.json`r`nfile_state = state\own.json`r`n", $utf8)
    Assert-Equal ([System.IO.Path]::Combine($cfg, 'state\own.json')) (New-SteamStreamHost 'sunshine' $root 'service').StatePath 'a relative file_state is inside the config folder'
    Assert-Equal '' (Read-SteamStreamHostId $statePath) 'no state file: no ID'
    Assert-Equal '' (Read-SteamStreamHostId '') 'no path: no ID'
    [System.IO.File]::WriteAllText($statePath, '{"root":{"named_devices":[{"name":"TV","cert":"-----BEGIN"}],"uniqueid":"6d5a841d-6d8d-870b-fc97-a5de28a56dd7"}}', $utf8)
    Assert-Equal '6d5a841d-6d8d-870b-fc97-a5de28a56dd7' (Read-SteamStreamHostId $statePath) 'the uniqueid, as written'
    [System.IO.File]::WriteAllText($statePath, "{`n  `"root`": {`n    `"uniqueid`": `"not-a-uuid`"`n  }`n}", $utf8)
    Assert-Equal '' (Read-SteamStreamHostId $statePath) 'a uniqueid that is no UUID: no ID'
    [System.IO.File]::WriteAllText($conf, "sunshine_name = test`r`n", $utf8)
    [System.IO.File]::WriteAllText($statePath, "{`n  `"root`": {`n    `"uniqueid`": `"ABCDEF01-2345-6789-ABCD-EF0123456789`"`n  }`n}", $utf8)
    $hw = New-SteamStreamWatch (New-SteamStreamHost 'sunshine' $root 'service')
    Assert-Equal 'ABCDEF01-2345-6789-ABCD-EF0123456789' $hw.HostId 'the watch reads the ID'

    # --- Discovery of the sensor "Streaming" -----------------------------------------------------------
    $names = Get-SteamEngineNames ''
    $d = Get-SteamEngineStreamDiscovery $names
    Assert-Equal 'homeassistant/binary_sensor/steam_pc_streaming/config' $d.Topic 'discovery topic'
    Assert-Equal 'steam_pc_streaming' $d.Config.unique_id 'unique_id'
    Assert-Equal 'binary_sensor.steam_pc_streaming' $d.Config.default_entity_id 'default_entity_id'
    Assert-Equal 'running' $d.Config.device_class 'device_class'
    Assert-Equal $true ($d.Config.json_attributes_template -match '"host_id": value_json.stream_host_id') 'attribute host_id'
    Assert-Equal 'steam/agent/state' $d.Config.state_topic 'state topic'
    Assert-Equal 'steam/agent/status' $d.Config.availability_topic 'unavailable while the agent is offline'
    Assert-Equal 'homeassistant/binary_sensor/steam_pc_kinderpc_streaming/config' (Get-SteamEngineStreamTopic (Get-SteamEngineNames 'Kinder-PC')) 'topic of a named PC'
} finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Output ("{0} passed, {1} failed." -f $script:passed, $script:failed)
if ($script:failed -gt 0) { exit 1 }
exit 0
