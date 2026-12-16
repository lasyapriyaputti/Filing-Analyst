<#
.SYNOPSIS
    Starts the native Windows Qdrant binary (>= 1.16) bound to 127.0.0.1.
.DESCRIPTION
    Resolves tools\qdrant\qdrant.exe (or qdrant on PATH), validates version >= 1.16,
    creates persistent local storage folders under data\qdrant\, configures
    QDRANT__* environment variables bound to 127.0.0.1:6333/6334, and runs Qdrant.
#>
[CmdletBinding()]
param(
    [int]$HttpPort = 6333,
    [int]$GrpcPort = 6334
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

$localExe = Join-Path $RepoRoot "tools\qdrant\qdrant.exe"
$qdrantExe = $null
if (Test-Path $localExe) {
    $qdrantExe = $localExe
}
else {
    $cmd = Get-Command qdrant -ErrorAction SilentlyContinue
    if ($cmd) {
        $qdrantExe = $cmd.Source
    }
}

if (-not $qdrantExe) {
    throw "Qdrant binary not found at $localExe or on PATH. Download qdrant-x86_64-pc-windows-msvc.zip (>= 1.16) from https://github.com/qdrant/qdrant/releases and extract to tools\qdrant\."
}

$verRaw = (& $qdrantExe --version 2>&1 | Out-String).Trim()
if ($verRaw -notmatch "(\d+)\.(\d+)\.(\d+)") {
    throw "Unable to parse Qdrant version from '$verRaw'."
}
$qdrantVer = [version]"$($Matches[1]).$($Matches[2]).$($Matches[3])"
if ($qdrantVer -lt [version]"1.16.0") {
    throw "Qdrant >= 1.16.0 is required for RRF k support; found $qdrantVer at $qdrantExe."
}

$storagePath = Join-Path $RepoRoot "data\qdrant\storage"
$snapshotsPath = Join-Path $RepoRoot "data\qdrant\snapshots"
New-Item -ItemType Directory -Force -Path $storagePath | Out-Null
New-Item -ItemType Directory -Force -Path $snapshotsPath | Out-Null

# Force loopback binding (never 0.0.0.0) and persistent repo-local storage.
$env:QDRANT__STORAGE__STORAGE_PATH = $storagePath
$env:QDRANT__STORAGE__SNAPSHOTS_PATH = $snapshotsPath
$env:QDRANT__SERVICE__HOST = "127.0.0.1"
$env:QDRANT__SERVICE__HTTP_PORT = "$HttpPort"
$env:QDRANT__SERVICE__GRPC_PORT = "$GrpcPort"

# Optional API key from process env or .env (never echoed).
$qdrantApiKey = [Environment]::GetEnvironmentVariable("FA_QDRANT_API_KEY")
if ([string]::IsNullOrWhiteSpace($qdrantApiKey)) {
    $dotEnvPath = Join-Path $RepoRoot ".env"
    if (Test-Path $dotEnvPath) {
        foreach ($line in (Get-Content $dotEnvPath -ErrorAction SilentlyContinue)) {
            $trimmed = $line.Trim()
            if ($trimmed -eq "" -or $trimmed.StartsWith("#")) { continue }
            $parts = $trimmed -split "=", 2
            if ($parts.Length -eq 2 -and $parts[0].Trim() -eq "FA_QDRANT_API_KEY") {
                $qdrantApiKey = $parts[1].Trim().Trim('"').Trim("'")
                break
            }
        }
    }
}
if (-not [string]::IsNullOrWhiteSpace($qdrantApiKey)) {
    $env:QDRANT__SERVICE__API_KEY = $qdrantApiKey
}

$configPath = Join-Path $RepoRoot "config\qdrant.yaml"
Write-Host "Starting Qdrant $qdrantVer on 127.0.0.1:$HttpPort (gRPC $GrpcPort), storage: $storagePath"

Push-Location $RepoRoot
try {
    if (Test-Path $configPath) {
        & $qdrantExe --config-path $configPath
    }
    else {
        & $qdrantExe
    }
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
