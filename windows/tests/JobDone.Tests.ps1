# Tests of job_done.json in common\mqtt_publish.ps1 (Add-SteamJobDone, Get-SteamJobDone): the times
# report.ps1 takes the source 'ha' of the update history from.
# Plain Windows PowerShell 5.1, no test module: run it with
#   powershell -NoProfile -ExecutionPolicy Bypass -File windows\tests\JobDone.Tests.ps1
# Exit code 0 when all tests pass, 1 otherwise. Works in a temporary folder only.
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

$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ('se-jobdone-' + [guid]::NewGuid().ToString('N'))
[void](New-Item -ItemType Directory -Path $tmp)
try {
    $SteamEngineJobDone = Join-Path $tmp 'job_done.json'

    $d = Get-SteamJobDone
    Assert-Equal 0 $d.installed.Count 'no file: nothing installed'
    Assert-Equal 0 $d.removed.Count 'no file: nothing removed'

    Assert-Equal '' (Add-SteamJobDone 'installed' '1000') 'first entry written'
    Assert-Equal '' (Add-SteamJobDone 'removed' '2000') 'second entry written'
    Assert-Equal '' (Add-SteamJobDone 'installed' '3000') 'third entry written'
    Assert-Equal $false (Test-Path -LiteralPath ($SteamEngineJobDone + '.tmp')) 'no temporary file left'
    $d = Get-SteamJobDone
    Assert-Equal '1000,3000' ((@($d.installed.Keys) | Sort-Object) -join ',') 'installed games'
    Assert-Equal '2000' (@($d.removed.Keys) -join ',') 'removed games'
    Assert-Equal 'DateTime' $d.installed['1000'].GetType().Name 'times are DateTime'
    Assert-Equal $true ([math]::Abs(((Get-Date) - $d.installed['1000']).TotalSeconds) -lt 5) 'time is now'

    # Old entries go, a new time replaces the old one
    $old = (Get-Date).AddDays(-61).ToString('yyyy-MM-dd HH:mm:ss', [System.Globalization.CultureInfo]::InvariantCulture)
    [System.IO.File]::WriteAllText($SteamEngineJobDone, ('{"installed": {"1000": "' + $old + '", "4000": "' + $old + '"}, "removed": {}}'))
    [void](Add-SteamJobDone 'installed' '1000')
    $d = Get-SteamJobDone
    Assert-Equal '1000' (@($d.installed.Keys) -join ',') 'entry older than 60 days dropped'
    Assert-Equal $true ([math]::Abs(((Get-Date) - $d.installed['1000']).TotalSeconds) -lt 5) 'newer time replaces the old one'

    # Broken file or values: nothing, no error; a bad value is left out
    [System.IO.File]::WriteAllText($SteamEngineJobDone, '{"installed": {"1000": ')
    Assert-Equal 0 (Get-SteamJobDone).installed.Count 'half a file: nothing'
    [System.IO.File]::WriteAllText($SteamEngineJobDone, '{"installed": {"1000": "yesterday", "x": "2026-01-01 10:00:00", "5000": "2026-01-01 10:00:00"}}')
    $d = Get-SteamJobDone
    Assert-Equal '5000' (@($d.installed.Keys) -join ',') 'bad time and bad app ID left out'
    Assert-Equal 0 $d.removed.Count 'missing kind: empty'

    # A folder that cannot be written: the problem comes back, nothing throws
    $SteamEngineJobDone = Join-Path $tmp 'missing\job_done.json'
    Assert-Equal $true ((Add-SteamJobDone 'installed' '1000') -ne '') 'problem returned'
} finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Output ("{0} passed, {1} failed." -f $script:passed, $script:failed)
if ($script:failed -gt 0) { exit 1 }
exit 0
