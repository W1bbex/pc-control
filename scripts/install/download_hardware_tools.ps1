param(
    [switch]$VerifyOnly,
    [string]$SensorsArchivePath = "",
    [string]$PsExecPath = "",
    [switch]$SkipPsExec,
    [string]$ReleaseTag = "sensors-v1",
    [string]$Repo = "W1bbex/pc-control",
    [string]$RootDir = ""
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

if ([string]::IsNullOrWhiteSpace($RootDir)) {
    $resolvedRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
} else {
    $resolvedRoot = (Resolve-Path -LiteralPath $RootDir).Path
}

$hardwareDir = Join-Path $resolvedRoot "hardware"
$sensorsDir = Join-Path $hardwareDir "sensors"
$sumsFile = Join-Path $hardwareDir "SHA256SUMS.txt"

if (-not (Test-Path -LiteralPath $sumsFile -PathType Leaf)) {
    Write-Error "Checksum manifest not found: $sumsFile"
    exit 1
}

function Get-Sha256Lower {
    param([Parameter(Mandatory = $true)][string]$FilePath)
    if (-not (Test-Path -LiteralPath $FilePath -PathType Leaf)) {
        throw "File not found for checksum verification: $FilePath"
    }
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $stream = [System.IO.File]::OpenRead($FilePath)
    try {
        $hashBytes = $sha.ComputeHash($stream)
        return [System.BitConverter]::ToString($hashBytes).Replace("-", "").ToLowerInvariant()
    } finally {
        $stream.Dispose()
        $sha.Dispose()
    }
}

function Assert-FileSha256 {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string]$ExpectedHash,
        [Parameter(Mandatory = $true)][string]$Label
    )
    if (-not (Test-Path -LiteralPath $FilePath -PathType Leaf)) {
        throw "Missing required file ($Label): $FilePath"
    }
    $actual = Get-Sha256Lower -FilePath $FilePath
    if ($actual -ne $ExpectedHash.ToLowerInvariant()) {
        throw "SHA-256 mismatch for $Label ($FilePath): expected $ExpectedHash, got $actual"
    }
}

function Read-ChecksumsManifest {
    param([Parameter(Mandatory = $true)][string]$ManifestPath)
    $map = @{}
    $lines = Get-Content -LiteralPath $ManifestPath -Encoding UTF8
    foreach ($rawLine in $lines) {
        $line = $rawLine.Trim()
        if ([string]::IsNullOrWhiteSpace($line) -or $line.StartsWith("#")) {
            continue
        }
        if ($line -match '^([0-9a-fA-F]{64})\s+\*?(.+)$') {
            $hash = $Matches[1].ToLowerInvariant()
            $rel = ($Matches[2].Trim() -replace '\\', '/')
            $map[$rel] = $hash
        } else {
            throw "Malformed line in SHA256SUMS.txt: $rawLine"
        }
    }
    if ($map.Count -eq 0) {
        throw "Checksum manifest is empty: $ManifestPath"
    }
    return $map
}

function Expand-ZipSafe {
    param(
        [Parameter(Mandatory = $true)][string]$ArchivePath,
        [Parameter(Mandatory = $true)][string]$DestDir,
        [Parameter(Mandatory = $false)][string]$SingleEntryName = ""
    )
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $destFull = [System.IO.Path]::GetFullPath($DestDir)
    if (-not $destFull.EndsWith([System.IO.Path]::DirectorySeparatorChar)) {
        $destFull = $destFull + [System.IO.Path]::DirectorySeparatorChar
    }

    $zip = [System.IO.Compression.ZipFile]::OpenRead($ArchivePath)
    try {
        foreach ($entry in $zip.Entries) {
            if ([string]::IsNullOrEmpty($entry.Name)) {
                continue
            }
            if (-not [string]::IsNullOrEmpty($SingleEntryName)) {
                if ($entry.Name -ne $SingleEntryName) {
                    continue
                }
            }
            $normalizedEntry = $entry.FullName -replace '\\', '/'
            if ($normalizedEntry.StartsWith("/") -or $normalizedEntry.Contains(":")) {
                throw "Unsafe zip entry path rejected: $($entry.FullName)"
            }
            $targetPath = [System.IO.Path]::GetFullPath((Join-Path $destFull $normalizedEntry))
            if (-not $targetPath.StartsWith($destFull, [System.StringComparison]::OrdinalIgnoreCase)) {
                throw "Zip Slip attempt rejected: $($entry.FullName)"
            }
            $parentDir = Split-Path -Parent $targetPath
            if (-not [string]::IsNullOrEmpty($parentDir) -and -not (Test-Path -LiteralPath $parentDir)) {
                New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
            }
            [System.IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $targetPath, $true)
        }
    } finally {
        $zip.Dispose()
    }
}

$manifest = Read-ChecksumsManifest -ManifestPath $sumsFile
$sensorEntries = @($manifest.Keys | Where-Object { $_ -like "hardware/sensors/*" } | Sort-Object)
if ($sensorEntries.Count -eq 0) {
    Write-Error "No hardware/sensors/* entries found in $sumsFile"
    exit 1
}

if ($VerifyOnly) {
    $verified = 0
    foreach ($rel in $sensorEntries) {
        $fullPath = Join-Path $resolvedRoot ($rel -replace '/', '\')
        Assert-FileSha256 -FilePath $fullPath -ExpectedHash $manifest[$rel] -Label $rel
        $verified++
    }
    if (-not $SkipPsExec -and $manifest.ContainsKey("hardware/PsExec64.exe")) {
        $psExecTarget = Join-Path $hardwareDir "PsExec64.exe"
        Assert-FileSha256 -FilePath $psExecTarget -ExpectedHash $manifest["hardware/PsExec64.exe"] -Label "hardware/PsExec64.exe"
        $verified++
    }
    Write-Output "Verified $verified hardware binary checksum(s) OK."
    exit 0
}

$tmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("pc-control-hw-" + [System.Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $tmpRoot -Force | Out-Null

try {
    # 1. Sensors bundle
    $archiveKey = "pc-control-sensors-win-x64.zip"
    if (-not $manifest.ContainsKey($archiveKey)) {
        throw "Manifest missing expected archive entry: $archiveKey"
    }

    if ([string]::IsNullOrWhiteSpace($SensorsArchivePath)) {
        $zipFile = Join-Path $tmpRoot "pc-control-sensors-win-x64.zip"
        $url = "https://github.com/$Repo/releases/download/$ReleaseTag/pc-control-sensors-win-x64.zip"
        Write-Output "Downloading $url ..."
        Invoke-WebRequest -Uri $url -OutFile $zipFile -UseBasicParsing
    } else {
        $zipFile = (Resolve-Path -LiteralPath $SensorsArchivePath).Path
    }

    Assert-FileSha256 -FilePath $zipFile -ExpectedHash $manifest[$archiveKey] -Label $archiveKey

    $sensorsStage = Join-Path $tmpRoot "sensors_stage"
    New-Item -ItemType Directory -Path $sensorsStage -Force | Out-Null
    Expand-ZipSafe -ArchivePath $zipFile -DestDir $sensorsStage

    foreach ($rel in $sensorEntries) {
        $fileName = [System.IO.Path]::GetFileName($rel)
        $stagedFile = Join-Path $sensorsStage $fileName
        Assert-FileSha256 -FilePath $stagedFile -ExpectedHash $manifest[$rel] -Label $rel
    }

    if (-not (Test-Path -LiteralPath $sensorsDir)) {
        New-Item -ItemType Directory -Path $sensorsDir -Force | Out-Null
    }
    foreach ($rel in $sensorEntries) {
        $fileName = [System.IO.Path]::GetFileName($rel)
        Copy-Item -LiteralPath (Join-Path $sensorsStage $fileName) -Destination (Join-Path $sensorsDir $fileName) -Force
    }
    Write-Output "Installed $($sensorEntries.Count) verified sensor binaries into $sensorsDir"

    # 2. PsExec64.exe
    if (-not $SkipPsExec) {
        if (-not $manifest.ContainsKey("hardware/PsExec64.exe")) {
            throw "Manifest missing expected entry: hardware/PsExec64.exe"
        }
        $psExecTarget = Join-Path $hardwareDir "PsExec64.exe"
        $expectedPsHash = $manifest["hardware/PsExec64.exe"]

        $needInstall = $true
        if ([string]::IsNullOrWhiteSpace($PsExecPath) -and (Test-Path -LiteralPath $psExecTarget -PathType Leaf)) {
            if ((Get-Sha256Lower -FilePath $psExecTarget) -eq $expectedPsHash) {
                Write-Output "Verified existing $psExecTarget"
                $needInstall = $false
            }
        }

        if ($needInstall) {
            if ([string]::IsNullOrWhiteSpace($PsExecPath)) {
                $psZip = Join-Path $tmpRoot "PSTools.zip"
                $psUrl = "https://download.sysinternals.com/files/PSTools.zip"
                Write-Output "Downloading $psUrl ..."
                Invoke-WebRequest -Uri $psUrl -OutFile $psZip -UseBasicParsing
                $psStage = Join-Path $tmpRoot "psexec_stage"
                New-Item -ItemType Directory -Path $psStage -Force | Out-Null
                Expand-ZipSafe -ArchivePath $psZip -DestDir $psStage -SingleEntryName "PsExec64.exe"
                $psCandidate = Join-Path $psStage "PsExec64.exe"
            } else {
                $psCandidate = (Resolve-Path -LiteralPath $PsExecPath).Path
            }

            Assert-FileSha256 -FilePath $psCandidate -ExpectedHash $expectedPsHash -Label "hardware/PsExec64.exe"
            if (-not (Test-Path -LiteralPath $hardwareDir)) {
                New-Item -ItemType Directory -Path $hardwareDir -Force | Out-Null
            }
            Copy-Item -LiteralPath $psCandidate -Destination $psExecTarget -Force
            Write-Output "Installed verified PsExec64.exe into $psExecTarget"
        }
    }
} finally {
    if (Test-Path -LiteralPath $tmpRoot) {
        Remove-Item -LiteralPath $tmpRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
