# Tests of the vdf/acf readers in common\mqtt_publish.ps1: ConvertFrom-SteamVdf (strict and tolerant),
# Get-SteamAcf, Get-SteamAcfNumber and Get-SteamLibraryBlocks.
# Plain Windows PowerShell 5.1, no test module: run it with
#   powershell -NoProfile -ExecutionPolicy Bypass -File windows\tests\Vdf.Tests.ps1
# Exit code 0 when all tests pass, 1 otherwise. Works on text only, no files.
# The samples have the form Steam writes, with made-up values.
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

$manifest = @'
"AppState"
{
	"appid"		"1000"
	"universe"		"1"
	"name"		"Sample \"Game\""
	"StateFlags"		"4"
	"installdir"		"Sample Game"
	"LastUpdated"		"1790000000"
	"SizeOnDisk"		"12345678901"
	"buildid"		"222"
	"InstalledDepots"
	{
		"1001"
		{
			"manifest"		"9000000000000000001"
			"size"		"100"
		}
		"1002"
		{
			"manifest"		"9000000000000000002"
			"size"		"200"
			"dlcappid"		"1003"
		}
	}
	"StagedDepots"
	{
		"1001"
		{
			"manifest"		"9000000000000000099"
		}
	}
}
'@

$libraries = @'
"libraryfolders"
{
	"0"
	{
		"path"		"C:\\Program Files (x86)\\Steam"
		"label"		""
		"contentid"		"111"
		"apps"
		{
		}
	}
	"1"
	{
		"path"		"F:\\SteamLibrary"
		"label"		""
		"contentid"		"222"
		"apps"
		{
			"1000"		"12345678901"
			"2000"		"5"
		}
	}
}
'@

# --- ConvertFrom-SteamVdf, Get-SteamAcf, Get-SteamAcfNumber -------------------------------------
$a = Get-SteamAcf -Text $manifest
Assert-Equal '1000' $a['appid'] 'appid'
Assert-Equal 'Sample "Game"' $a['name'] 'escaped quotes resolved'
Assert-Equal 'Sample Game' $a['INSTALLDIR'] 'keys without case'
Assert-Equal 4 (Get-SteamAcfNumber $a 'StateFlags') 'StateFlags as number'
Assert-Equal 'Int64' (Get-SteamAcfNumber $a 'SizeOnDisk').GetType().Name 'numbers are int64'
Assert-Equal 12345678901 (Get-SteamAcfNumber $a 'SizeOnDisk') 'size over 4 GB'
Assert-Equal $true ($null -eq (Get-SteamAcfNumber $a 'BytesToDownload')) 'missing number: null'
Assert-Equal $true ($null -eq (Get-SteamAcfNumber $a 'name')) 'no number: null'
Assert-Equal $true ($null -eq (Get-SteamAcfNumber $a 'InstalledDepots')) 'a block is no number'
Assert-Equal $true ($null -eq (Get-SteamAcfNumber $null 'StateFlags')) 'no block: null'
Assert-Equal '1001,1002' (@($a['InstalledDepots'].Keys) -join ',') 'depots in file order'
Assert-Equal '9000000000000000001' $a['InstalledDepots']['1001']['manifest'] 'installed, not staged, manifest'
Assert-Equal 0 (Get-SteamAcf -Text '').Count 'no text: empty block'
Assert-Equal 0 (Get-SteamAcf -Path 'Z:\does\not\exist.acf').Count 'missing file: empty block'

# A manifest cut off while Steam writes it: the values before the cut count
$cut = Get-SteamAcf -Text $manifest.Substring(0, $manifest.IndexOf('"installdir"') + 20)
Assert-Equal 4 (Get-SteamAcfNumber $cut 'StateFlags') 'cut off: value before the cut'
Assert-Equal $true ($null -eq $cut['installdir']) 'cut off: value in the cut is missing'
Assert-Equal $true ($null -eq (Get-SteamAcfNumber $cut 'SizeOnDisk')) 'cut off: value after the cut is missing'
$cutFlags = Get-SteamAcf -Text $manifest.Substring(0, $manifest.IndexOf('"StateFlags"') + 15)
Assert-Equal $true ($null -eq (Get-SteamAcfNumber $cutFlags 'StateFlags')) 'cut off in StateFlags: null, not 0'

# Of two equal keys the first counts
$dup = ConvertFrom-SteamVdf '"r" { "k" "1" "K" "2" }'
Assert-Equal '1' $dup['r']['k'] 'first of two equal keys'

# Strict
Assert-Equal $false ($null -eq (ConvertFrom-SteamVdf $manifest -Strict)) 'strict: well-formed'
Assert-Equal $true ($null -eq (ConvertFrom-SteamVdf $manifest.Substring(0, $manifest.Length - 3) -Strict)) 'strict: cut off'
Assert-Equal $true ($null -eq (ConvertFrom-SteamVdf ($manifest + '}') -Strict)) 'strict: extra brace'
Assert-Equal $true ($null -eq (ConvertFrom-SteamVdf ($manifest + $manifest) -Strict)) 'strict: two roots'
Assert-Equal $true ($null -eq (ConvertFrom-SteamVdf '"r" { "k" x "v" }' -Strict)) 'strict: text outside quotes'
Assert-Equal $true ($null -eq (ConvertFrom-SteamVdf '"r" { "k" }' -Strict)) 'strict: key without value'
Assert-Equal $true ($null -eq (ConvertFrom-SteamVdf '"r" "v"' -Strict)) 'strict: root without block'
Assert-Equal 'v' (ConvertFrom-SteamVdf '"r" { "k" x "v" }')['r']['k'] 'tolerant: text outside quotes skipped'

# --- Get-SteamLibraryBlocks ----------------------------------------------------------------------
$b = Get-SteamLibraryBlocks $libraries
Assert-Equal 2 $b.Count 'two libraries'
Assert-Equal 'C:\Program Files (x86)\Steam' $b[0].Path 'path unescaped'
Assert-Equal 0 $b[0].Index 'index of the main folder'
Assert-Equal 1 $b[1].Index 'index of the second library'
Assert-Equal '222' $b[1].ContentId 'contentid'
Assert-Equal '1000,2000' ($b[1].AppIds -join ',') 'app ids of a library'
Assert-Equal 0 @($b[0].AppIds).Count 'no apps'
Assert-Equal $true ($null -eq (Get-SteamLibraryBlocks $libraries.Substring(0, $libraries.Length - 4))) 'cut off: null'
Assert-Equal $true ($null -eq (Get-SteamLibraryBlocks ($libraries -replace '"libraryfolders"', '"other"'))) 'other root: null'
Assert-Equal $true ($null -eq (Get-SteamLibraryBlocks '')) 'empty: null'

Write-Output ("{0} passed, {1} failed." -f $script:passed, $script:failed)
if ($script:failed -gt 0) { exit 1 }
exit 0
