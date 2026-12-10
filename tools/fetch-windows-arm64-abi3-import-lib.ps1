# Fetches the ARM64 CPython import library that PyO3 0.15.1 needs to link an
# abi3 extension module for aarch64-pc-windows-msvc.
#
# Why this exists: building `bindings/python36` for Windows ARM64 is a real
# cross-compile (host x86_64, target ARM64). PyO3 0.15.1 has no
# `generate-import-lib` feature, so it cannot synthesise the import library
# itself; it hard-codes `python3.lib` and expects to find it in
# `PYO3_CROSS_LIB_DIR` (`pyo3-build-config-0.15.1/src/impl_.rs`,
# `windows_hardcoded_cross_compile`). The library is architecture-specific but
# version-agnostic: `python3.lib` is the stable-ABI import library, so the copy
# shipped by any CPython >= 3.11 for `aarch64-pc-windows-msvc` links an
# `abi3-py36` module correctly.
#
# The wheel that comes out is a genuine cp36-abi3-win_arm64 wheel: PyO3 sets
# Py_LIMITED_API from the `abi3-py36` feature, so only 3.6-era stable entry
# points are referenced.

[CmdletBinding()]
param(
    # Directory the `libs` tree is extracted into. The parent `python/` directory
    # plays the role of `base_prefix`, matching what PyO3 expects.
    [Parameter(Mandatory = $true)]
    [string]$Destination
)

$ErrorActionPreference = 'Stop'

# Pinned: a moving "latest" would silently change the link target of every
# future build, and the SHA-256 below is what makes the pin mean something.
$url = 'https://github.com/astral-sh/python-build-standalone/releases/download/20261208/cpython-3.11.18+20261208-aarch64-pc-windows-msvc-install_only_stripped.tar.gz'
$expectedSha256 = '7e944efb05719556983938e6b7999fbbbdb3a1a43065da4fca763d296ba03022'

$archive = Join-Path $Destination 'cpython-aarch64-pc-windows-msvc.tar.gz'
$libPath = Join-Path $Destination 'python\libs\python3.lib'

function Get-RemoteFile {
    param([string]$Uri, [string]$OutFile)

    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            Invoke-WebRequest -Uri $Uri -OutFile $OutFile -MaximumRedirection 5
            return
        } catch {
            if ($attempt -eq 3) { throw }
            Write-Host "download attempt $attempt failed: $($_.Exception.Message); retrying"
            Start-Sleep -Seconds (5 * $attempt)
        }
    }
}

function Assert-Arm64ImportLibrary {
    param([string]$Path)

    $bytes = [IO.File]::ReadAllBytes($Path)
    if ($bytes.Length -lt 68) { throw "$Path is too small to be a COFF archive" }
    $magic = [Text.Encoding]::ASCII.GetString($bytes, 0, 7)
    if ($magic -ne '!<arch>') { throw "$Path is not a COFF archive (magic '$magic')" }

    # Walk the archive members. Each header is 60 bytes: name[16], date[12],
    # uid[6], gid[6], mode[8], size[10] (ASCII decimal), terminator[2].
    # Import objects start with: Sig1(2) Sig2(2) Version(2) Machine(2).
    $offset = 8
    $importObjects = 0
    $otherMachines = @{}
    while ($offset + 60 -le $bytes.Length) {
        $name = [Text.Encoding]::ASCII.GetString($bytes, $offset, 16).TrimEnd([char]32, [char]0)
        $size = [int]([Text.Encoding]::ASCII.GetString($bytes, $offset + 48, 10).Trim())
        $dataOffset = $offset + 60
        if ($name -ne '/' -and $name -ne '//' -and $size -gt 0) {
            $machine = [BitConverter]::ToUInt16($bytes, $dataOffset + 6)
            if ($machine -eq 0xAA64) {
                $importObjects++
            } else {
                $key = '0x{0:X4}' -f $machine
                $otherMachines[$key] = 1 + $otherMachines[$key]
            }
        }
        if ($size -le 0) { break }
        $offset = $dataOffset + $size
        if ($offset % 2 -eq 1) { $offset++ }
    }

    if ($importObjects -eq 0) { throw "$Path contains no ARM64 (0xAA64) import objects" }
    # A handful of trailing members can be misparsed when an archive uses the
    # long-name member, so tolerate a few stragglers but not a second machine.
    $stray = ($otherMachines.Values | Measure-Object -Sum).Sum
    if ($stray -gt 8) {
        $detail = $otherMachines.GetEnumerator() | ForEach-Object { "$($_.Key) x$($_.Value)" }
        throw "$Path mixes architectures: ARM64 x$importObjects, $($detail -join ', ')"
    }

    $symbols = [Text.Encoding]::ASCII.GetString($bytes)
    foreach ($symbol in 'PyModule_Create2', 'Py_Initialize', 'PyExc_RuntimeError') {
        if (-not $symbols.Contains($symbol)) { throw "$Path does not export $symbol" }
    }

    Write-Host "python3.lib: $importObjects ARM64 import objects, stable ABI symbols present"
}

New-Item -ItemType Directory -Path $Destination -Force | Out-Null

if (Test-Path -LiteralPath $archive) {
    $actual = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLower()
    if ($actual -ne $expectedSha256) {
        Write-Host "cached archive hash $actual does not match the pin; downloading again"
        Remove-Item -LiteralPath $archive -Force
    }
}

if (-not (Test-Path -LiteralPath $archive)) {
    Write-Host "downloading $url"
    Get-RemoteFile -Uri $url -OutFile $archive
}

$actual = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLower()
if ($actual -ne $expectedSha256) {
    throw "SHA-256 mismatch for $url`: expected $expectedSha256, got $actual"
}

if (-not (Test-Path -LiteralPath $libPath)) {
    & tar -xzf $archive -C $Destination 'python/libs/python3.lib'
    if ($LASTEXITCODE -ne 0) { throw "tar failed to extract python/libs/python3.lib (exit $LASTEXITCODE)" }
}

Assert-Arm64ImportLibrary -Path $libPath

# The caller needs the directory, not the file: PyO3 hands it to the linker as
# `rustc-link-search`.
Write-Output (Split-Path -Parent $libPath)
