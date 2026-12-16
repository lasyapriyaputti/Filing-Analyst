<#
.SYNOPSIS
    Task runner for Filing Analyst on Windows (PowerShell).
.DESCRIPTION
    Replaces Makefile with native PowerShell commands:
      .\tasks.ps1 setup   - install Python 3.12 (if needed) and sync uv environment
      .\tasks.ps1 lint    - run ruff check, ruff format --check, and mypy
      .\tasks.ps1 test    - run unit tests with pytest
      .\tasks.ps1 qdrant  - start native Windows Qdrant server on 127.0.0.1:6333/6334
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet("help", "setup", "lint", "test", "qdrant")]
    [string]$Task = "help"
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path $PSScriptRoot).Path

function Get-UvExecutable {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidates = @(
        (Join-Path $env:USERPROFILE ".local\bin\uv.exe"),
        (Join-Path $env:USERPROFILE ".cargo\bin\uv.exe"),
        (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\uv.exe")
    )
    $wingetPkg = Get-ChildItem (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages\astral-sh.uv_*\uv.exe") -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($wingetPkg) { $candidates += $wingetPkg.FullName }
    foreach ($path in $candidates) {
        if ($path -and (Test-Path $path)) { return $path }
    }
    throw "uv not found on PATH or standard install locations. Install uv first (see docs/ENVIRONMENT.md)."
}

function Invoke-Checked {
    param(
        [string]$Exe,
        [string[]]$Arguments
    )
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
}

Push-Location $RepoRoot
try {
    switch ($Task) {
        "help" {
            Write-Host "Filing Analyst tasks:"
            Write-Host "  .\tasks.ps1 setup   Install Python 3.12 and sync dependencies with uv"
            Write-Host "  .\tasks.ps1 lint    Run ruff check, ruff format --check, and mypy"
            Write-Host "  .\tasks.ps1 test    Run unit tests (tests/unit)"
            Write-Host "  .\tasks.ps1 qdrant  Start native Windows Qdrant server on 127.0.0.1:6333"
        }
        "setup" {
            $uv = Get-UvExecutable
            Invoke-Checked -Exe $uv -Arguments @("python", "install", "3.12")
            $lockFile = Join-Path $RepoRoot "uv.lock"
            if (Test-Path $lockFile) {
                Invoke-Checked -Exe $uv -Arguments @("sync", "--frozen", "--all-groups")
            }
            else {
                Invoke-Checked -Exe $uv -Arguments @("sync", "--all-groups")
            }
        }
        "lint" {
            $uv = Get-UvExecutable
            Invoke-Checked -Exe $uv -Arguments @("run", "ruff", "check", "src", "tests")
            Invoke-Checked -Exe $uv -Arguments @("run", "ruff", "format", "--check", "src", "tests")
            Invoke-Checked -Exe $uv -Arguments @("run", "mypy", "src")
        }
        "test" {
            $uv = Get-UvExecutable
            Invoke-Checked -Exe $uv -Arguments @("run", "pytest", "tests/unit")
        }
        "qdrant" {
            $scriptPath = Join-Path $RepoRoot "scripts\start_qdrant.ps1"
            & $scriptPath
            if ($LASTEXITCODE -ne 0) {
                exit $LASTEXITCODE
            }
        }
    }
}
finally {
    Pop-Location
}
