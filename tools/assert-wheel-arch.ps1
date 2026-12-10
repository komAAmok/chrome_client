# Asserts that a Windows wheel really is for the architecture its filename
# claims.
#
# The existing wheel check only proved that `minicronet.dll` was inside the
# archive. That is silent about architecture: a build that links the host's
# import library still produces a wheel named after the requested platform, and
# pip will happily install it on a machine that cannot load it. Reading the PE
# machine field of every native file in the wheel catches exactly that, and
# catches a mis-tagged wheel too.

[CmdletBinding()]
param(
    # Path to the .whl file.
    [Parameter(Mandatory = $true)]
    [string]$Wheel,

    # Expected COFF machine of every native file: AMD64, X86, ARM64 or ARM.
    [Parameter(Mandatory = $true)]
    [ValidateSet('AMD64', 'X86', 'ARM64', 'ARM')]
    [string]$ExpectedMachine,

    # Substring the filename must contain, e.g. `cp36-abi3-win_arm64`. Comparing
    # against a bare platform tag would let a cp39 wheel pass on a cp36 row.
    [Parameter(Mandatory = $true)]
    [string]$ExpectedTag
)

$ErrorActionPreference = 'Stop'

$machines = @{
    'AMD64' = 0x8664
    'X86'   = 0x014C
    'ARM64' = 0xAA64
    'ARM'   = 0x01C4
}
$expected = $machines[$ExpectedMachine]
$reverse = @{}
foreach ($key in $machines.Keys) { $reverse[$machines[$key]] = $key }

if (-not (Test-Path -LiteralPath $Wheel)) { throw "wheel not found: $Wheel" }

$name = Split-Path -Leaf $Wheel
if (-not $name.Contains($ExpectedTag)) {
    throw "wheel filename '$name' does not contain the expected tag '$ExpectedTag'"
}

Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [IO.Compression.ZipFile]::OpenRead((Resolve-Path -LiteralPath $Wheel))
try {
    $native = @()
    foreach ($entry in $zip.Entries) {
        if ($entry.FullName -match '\.(pyd|dll)$') {
            $stream = $entry.Open()
            try {
                $buffer = New-Object byte[] ([int]$entry.Length)
                $read = 0
                while ($read -lt $buffer.Length) {
                    $n = $stream.Read($buffer, $read, $buffer.Length - $read)
                    if ($n -le 0) { break }
                    $read += $n
                }
            } finally {
                $stream.Dispose()
            }

            if ($read -lt 64) { throw "$($entry.FullName) is too small to be a PE file" }
            if ([Text.Encoding]::ASCII.GetString($buffer, 0, 2) -ne 'MZ') {
                throw "$($entry.FullName) has no MZ header"
            }
            $peOffset = [BitConverter]::ToInt32($buffer, 0x3C)
            if ($peOffset -lt 0 -or $peOffset + 6 -gt $read) { throw "$($entry.FullName) has an invalid e_lfanew" }
            if ([Text.Encoding]::ASCII.GetString($buffer, $peOffset, 4) -ne "PE`0`0") {
                throw "$($entry.FullName) has no PE signature"
            }
            $machine = [BitConverter]::ToUInt16($buffer, $peOffset + 4)
            $native += [pscustomobject]@{ Entry = $entry.FullName; Machine = $machine }
        }
    }
} finally {
    $zip.Dispose()
}

if ($native.Count -eq 0) { throw "$name contains no .pyd or .dll" }
if (-not ($native.Entry | Where-Object { $_ -like '*minicronet.dll' })) {
    throw "$name does not bundle minicronet.dll"
}

$mismatched = $native | Where-Object { $_.Machine -ne $expected }
if ($mismatched) {
    $detail = $mismatched | ForEach-Object {
        # The machine field is UInt16 while the lookup table is keyed by Int32.
        $value = [int]$_.Machine
        $label = if ($reverse.ContainsKey($value)) { $reverse[$value] } else { ('0x{0:X4}' -f $value) }
        "$($_.Entry) is $label"
    }
    throw "$name should be $ExpectedMachine but $($detail -join '; ')"
}

foreach ($file in $native) {
    Write-Host ("  {0,-48} {1}" -f $file.Entry, $ExpectedMachine)
}
Write-Host "$name : $($native.Count) native file(s), all $ExpectedMachine, tag '$ExpectedTag' ok"
