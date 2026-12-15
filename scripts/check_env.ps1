<#
.SYNOPSIS
    Verifies the native Windows development environment for Filing Analyst.
.DESCRIPTION
    Checks Python, uv, Git, MySQL 8.4 server version and login, Qdrant binary
    (>= 1.16) and port 6333, disk space (>= 15 GB), RAM (>= 16 GB), PYTHONUTF8,
    and Windows/Git long-path settings. Prints a pass/fail table.
#>
[CmdletBinding()]
param(
    [string]$MySqlHost = "127.0.0.1",
    [int]$MySqlPort = 3306,
    [string]$MySqlUser = "",
    [string]$MySqlDatabase = "",
    [string]$QdrantHost = "127.0.0.1",
    [int]$QdrantPort = 6333
)

$ErrorActionPreference = "Continue"
$ProgressPreference = "SilentlyContinue"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Results = New-Object System.Collections.Generic.List[PSCustomObject]

function Add-CheckResult {
    param(
        [string]$Check,
        [ValidateSet("PASS", "WARN", "FAIL")]
        [string]$Status,
        [string]$Observed,
        [string]$Expected,
        [string]$Fix = "-"
    )
    $Results.Add([PSCustomObject]@{
        Check    = $Check
        Status   = $Status
        Observed = $Observed
        Expected = $Expected
        Fix      = $Fix
    })
}

function Test-TcpPort {
    param(
        [string]$TargetHost,
        [int]$Port,
        [int]$TimeoutMs = 1500
    )
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect($TargetHost, $Port, $null, $null)
        $connected = $iar.AsyncWaitHandle.WaitOne($TimeoutMs, $false)
        if (-not $connected) {
            return $false
        }
        $client.EndConnect($iar)
        return $true
    }
    catch {
        return $false
    }
    finally {
        $client.Close()
    }
}

function Get-DotEnvValue {
    param([string]$Key)
    $envVal = [Environment]::GetEnvironmentVariable($Key)
    if (-not [string]::IsNullOrWhiteSpace($envVal)) {
        return $envVal
    }
    $dotEnvPath = Join-Path $RepoRoot ".env"
    if (Test-Path $dotEnvPath) {
        foreach ($line in (Get-Content $dotEnvPath -ErrorAction SilentlyContinue)) {
            $trimmed = $line.Trim()
            if ($trimmed -eq "" -or $trimmed.StartsWith("#")) { continue }
            $parts = $trimmed -split "=", 2
            if ($parts.Length -eq 2 -and $parts[0].Trim() -eq $Key) {
                return $parts[1].Trim().Trim('"').Trim("'")
            }
        }
    }
    return $null
}

# 1. uv
$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
$uvExe = $null
if ($uvCmd) {
    $uvExe = $uvCmd.Source
}
elseif (Test-Path "$env:USERPROFILE\.local\bin\uv.exe") {
    $uvExe = "$env:USERPROFILE\.local\bin\uv.exe"
}
elseif (Test-Path "$env:USERPROFILE\.cargo\bin\uv.exe") {
    $uvExe = "$env:USERPROFILE\.cargo\bin\uv.exe"
}

if ($uvExe) {
    $uvVer = (& $uvExe --version 2>&1 | Out-String).Trim()
    Add-CheckResult -Check "uv" -Status "PASS" -Observed $uvVer -Expected "uv installed"
}
else {
    Add-CheckResult -Check "uv" -Status "FAIL" -Observed "not found" -Expected "uv installed" `
        -Fix 'powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex" (or winget install astral-sh.uv), then reopen shell'
}

# 2. Python (3.12 required)
$pythonFound = $null
$pythonOk = $false
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if ($pyCmd) {
    $pyOut = (& $pyCmd.Source --version 2>&1 | Out-String).Trim()
    if ($pyOut -match "Python\s+(\d+)\.(\d+)\.(\d+)") {
        $maj = [int]$Matches[1]
        $min = [int]$Matches[2]
        $pythonFound = "$($Matches[1]).$($Matches[2]).$($Matches[3]) ($($pyCmd.Source))"
        if ($maj -eq 3 -and $min -eq 12) {
            $pythonOk = $true
        }
    }
    else {
        $pythonFound = $pyOut
    }
}
if (-not $pythonOk -and $uvExe) {
    $uvPyList = (& $uvExe python list --only-installed 2>&1 | Out-String).Trim()
    if ($uvPyList -match "3\.12\.\d+") {
        $pythonOk = $true
        $pythonFound = "uv-managed $($Matches[0]) (system: $pythonFound)"
    }
}
if ($pythonOk) {
    Add-CheckResult -Check "Python" -Status "PASS" -Observed $pythonFound -Expected "3.12"
}
else {
    $obs = if ($pythonFound) { $pythonFound } else { "not found" }
    Add-CheckResult -Check "Python" -Status "FAIL" -Observed $obs -Expected "3.12" `
        -Fix "Install uv then run: uv python install 3.12 (or winget install Python.Python.3.12)"
}

# 3. Git
$gitCmd = Get-Command git -ErrorAction SilentlyContinue
if ($gitCmd) {
    $gitVer = (& $gitCmd.Source --version 2>&1 | Out-String).Trim()
    Add-CheckResult -Check "Git" -Status "PASS" -Observed $gitVer -Expected "git installed"
}
else {
    Add-CheckResult -Check "Git" -Status "FAIL" -Observed "not found" -Expected "git installed" `
        -Fix "winget install Git.Git"
}

# 4. MySQL binaries & service
$mysqlCandidates = New-Object System.Collections.Generic.List[string]
$mysqlOnPath = Get-Command mysql -ErrorAction SilentlyContinue
if ($mysqlOnPath) { $mysqlCandidates.Add($mysqlOnPath.Source) }
Get-ChildItem "C:\Program Files\MySQL\MySQL Server *\bin\mysql.exe" -ErrorAction SilentlyContinue | ForEach-Object {
    if (-not $mysqlCandidates.Contains($_.FullName)) {
        $mysqlCandidates.Add($_.FullName)
    }
}

$preferredMysql = $null
$mysqlBinSummaries = New-Object System.Collections.Generic.List[string]
foreach ($exe in $mysqlCandidates) {
    $verOut = (& $exe --version 2>&1 | Out-String).Trim()
    $mysqlBinSummaries.Add($verOut)
    if ($verOut -match "Ver\s+8\.4\.") {
        $preferredMysql = $exe
    }
}
if (-not $preferredMysql -and $mysqlCandidates.Count -gt 0) {
    $preferredMysql = $mysqlCandidates[0]
}

if ($preferredMysql -and ($mysqlBinSummaries -join "`n") -match "Ver\s+8\.4\.") {
    Add-CheckResult -Check "MySQL 8.4 binary" -Status "PASS" -Observed ($mysqlBinSummaries -join "; ") -Expected "MySQL 8.4.x"
}
else {
    $obs = if ($mysqlBinSummaries.Count -gt 0) { $mysqlBinSummaries -join "; " } else { "no mysql.exe found" }
    Add-CheckResult -Check "MySQL 8.4 binary" -Status "FAIL" -Observed $obs -Expected "MySQL 8.4.x" `
        -Fix "Install MySQL 8.4 LTS (MySQL Installer / ZIP) and add 8.4 bin folder to PATH"
}

# Parse FA_DATABASE_URL if present (without exposing password)
$dbUrl = Get-DotEnvValue -Key "FA_DATABASE_URL"
$mysqlPass = $null
if ($dbUrl -and $dbUrl -match "^mysql(?:\+\w+)?://([^:@/]+)(?::([^@/]*))?@([^:/]+)(?::(\d+))?/([^?]+)") {
    if ([string]::IsNullOrWhiteSpace($MySqlUser)) { $MySqlUser = $Matches[1] }
    $mysqlPass = [Uri]::UnescapeDataString($Matches[2])
    $MySqlHost = $Matches[3]
    if ($Matches[4]) { $MySqlPort = [int]$Matches[4] }
    if ([string]::IsNullOrWhiteSpace($MySqlDatabase)) { $MySqlDatabase = $Matches[5] }
}

# 5. MySQL port & server version / login
$mysqlServiceInfo = "service check skipped/unavailable"
try {
    $svcs = Get-Service -Name "*mysql*" -ErrorAction Stop
    if ($svcs) {
        $mysqlServiceInfo = ($svcs | ForEach-Object { "$($_.Name)=$($_.Status)" }) -join ", "
    }
    else {
        $mysqlServiceInfo = "no MySQL Windows service found"
    }
}
catch {
    $mysqlServiceInfo = "SCM access restricted ($($_.Exception.Message))"
}

$mysqlPortOpen = Test-TcpPort -TargetHost $MySqlHost -Port $MySqlPort
if (-not $mysqlPortOpen) {
    Add-CheckResult -Check "MySQL server & login" -Status "FAIL" `
        -Observed "Port ${MySqlHost}:${MySqlPort} unreachable ($mysqlServiceInfo)" `
        -Expected "MySQL 8.4.x listening on ${MySqlHost}:${MySqlPort} & login succeeds" `
        -Fix "Start MySQL 8.4 Windows service (net start MySQL84) and configure fa user (T-0.4)"
}
else {
    if (-not $preferredMysql) {
        Add-CheckResult -Check "MySQL server & login" -Status "FAIL" `
            -Observed "Port ${MySqlHost}:${MySqlPort} open, but mysql.exe not found" `
            -Expected "MySQL 8.4.x login succeeds" `
            -Fix "Add MySQL 8.4 bin directory to PATH"
    }
    elseif ([string]::IsNullOrWhiteSpace($MySqlUser)) {
        Add-CheckResult -Check "MySQL server & login" -Status "FAIL" `
            -Observed "Port ${MySqlHost}:${MySqlPort} open ($mysqlServiceInfo); no credentials/FA_DATABASE_URL configured to test login" `
            -Expected "MySQL 8.4.x login succeeds" `
            -Fix "Set FA_DATABASE_URL (or pass -MySqlUser) after creating DB/user in T-0.4"
    }
    else {
        $prevPwd = $env:MYSQL_PWD
        try {
            if ($null -ne $mysqlPass -and $mysqlPass -ne "") {
                $env:MYSQL_PWD = $mysqlPass
            }
            $mysqlArgs = @("--protocol=TCP", "-h", $MySqlHost, "-P", "$MySqlPort", "-u", $MySqlUser, "--connect-timeout=3", "-N", "-B", "-e", "SELECT VERSION();")
            if (-not [string]::IsNullOrWhiteSpace($MySqlDatabase)) {
                $mysqlArgs += $MySqlDatabase
            }
            $srvVer = (& $preferredMysql @mysqlArgs 2>&1 | Out-String).Trim()
            if ($LASTEXITCODE -eq 0) {
                if ($srvVer -match "^8\.4\.") {
                    Add-CheckResult -Check "MySQL server & login" -Status "PASS" `
                        -Observed "Server $srvVer on ${MySqlHost}:${MySqlPort} (login ok as $MySqlUser)" `
                        -Expected "MySQL 8.4.x"
                }
                else {
                    Add-CheckResult -Check "MySQL server & login" -Status "FAIL" `
                        -Observed "Server $srvVer on ${MySqlHost}:${MySqlPort} (login ok, wrong version)" `
                        -Expected "MySQL 8.4.x" `
                        -Fix "Install and run MySQL 8.4 LTS instead of $srvVer"
                }
            }
            else {
                Add-CheckResult -Check "MySQL server & login" -Status "FAIL" `
                    -Observed "Port open, login failed: $srvVer" `
                    -Expected "MySQL 8.4.x login succeeds" `
                    -Fix "Verify MySQL user/grants (scripts\setup_mysql.sql in T-0.4) and FA_DATABASE_URL"
            }
        }
        finally {
            if ($null -eq $prevPwd) { Remove-Item Env:MYSQL_PWD -ErrorAction SilentlyContinue }
            else { $env:MYSQL_PWD = $prevPwd }
        }
    }
}

# 6. Qdrant binary (>= 1.16)
$localQdrant = Join-Path $RepoRoot "tools\qdrant\qdrant.exe"
$qdrantExe = $null
if (Test-Path $localQdrant) {
    $qdrantExe = $localQdrant
}
else {
    $qdrantCmd = Get-Command qdrant -ErrorAction SilentlyContinue
    if ($qdrantCmd) { $qdrantExe = $qdrantCmd.Source }
}

if ($qdrantExe) {
    $qVerRaw = (& $qdrantExe --version 2>&1 | Out-String).Trim()
    if ($qVerRaw -match "(\d+)\.(\d+)\.(\d+)") {
        $qVer = [version]"$($Matches[1]).$($Matches[2]).$($Matches[3])"
        if ($qVer -ge [version]"1.16.0") {
            Add-CheckResult -Check "Qdrant binary" -Status "PASS" -Observed "$qVerRaw ($qdrantExe)" -Expected ">= 1.16.0"
        }
        else {
            Add-CheckResult -Check "Qdrant binary" -Status "FAIL" -Observed "$qVerRaw ($qdrantExe)" -Expected ">= 1.16.0" `
                -Fix "Upgrade tools\qdrant\qdrant.exe to >= 1.16 from github.com/qdrant/qdrant/releases"
        }
    }
    else {
        Add-CheckResult -Check "Qdrant binary" -Status "FAIL" -Observed "$qVerRaw ($qdrantExe)" -Expected ">= 1.16.0" `
            -Fix "Verify tools\qdrant\qdrant.exe --version reports >= 1.16"
    }
}
else {
    Add-CheckResult -Check "Qdrant binary" -Status "FAIL" -Observed "not found at tools\qdrant\qdrant.exe or PATH" -Expected ">= 1.16.0" `
        -Fix "Download qdrant-x86_64-pc-windows-msvc.zip (>= 1.16) and unzip to tools\qdrant\"
}

# 7. Qdrant port (6333)
$qdrantPortOpen = Test-TcpPort -TargetHost $QdrantHost -Port $QdrantPort
if ($qdrantPortOpen) {
    try {
        $health = Invoke-RestMethod -Uri "http://${QdrantHost}:${QdrantPort}/healthz" -TimeoutSec 2 -ErrorAction Stop
        $rootInfo = Invoke-RestMethod -Uri "http://${QdrantHost}:${QdrantPort}/" -TimeoutSec 2 -ErrorAction SilentlyContinue
        $verText = if ($rootInfo -and $rootInfo.version) { "version $($rootInfo.version)" } else { "responding" }
        Add-CheckResult -Check "Qdrant port ($QdrantPort)" -Status "PASS" `
            -Observed "http://${QdrantHost}:${QdrantPort} $verText ($health)" -Expected "listening & healthy"
    }
    catch {
        Add-CheckResult -Check "Qdrant port ($QdrantPort)" -Status "FAIL" `
            -Observed "TCP $QdrantPort open, HTTP /healthz failed: $($_.Exception.Message)" -Expected "listening & healthy" `
            -Fix "Check Qdrant logs and restart via .\scripts\start_qdrant.ps1 (T-0.4)"
    }
}
else {
    Add-CheckResult -Check "Qdrant port ($QdrantPort)" -Status "FAIL" `
        -Observed "Port ${QdrantHost}:${QdrantPort} not reachable" -Expected "listening & healthy" `
        -Fix "Run .\scripts\start_qdrant.ps1 (created in T-0.4) or tools\qdrant\qdrant.exe"
}

# 8. Disk space (>= 15 GB on repo drive)
$driveRoot = [System.IO.Path]::GetPathRoot($RepoRoot)
$driveInfo = [System.IO.DriveInfo]::GetDrives() | Where-Object { $_.Name -eq $driveRoot -and $_.IsReady } | Select-Object -First 1
if ($driveInfo) {
    $freeGb = [math]::Round($driveInfo.AvailableFreeSpace / 1GB, 2)
    if ($freeGb -ge 15) {
        Add-CheckResult -Check "Disk space ($driveRoot)" -Status "PASS" -Observed "${freeGb} GB free" -Expected ">= 15 GB free"
    }
    else {
        Add-CheckResult -Check "Disk space ($driveRoot)" -Status "FAIL" -Observed "${freeGb} GB free" -Expected ">= 15 GB free" `
            -Fix "Free at least 15 GB on $driveRoot or point FA_DATA_DIR / FA_HF_HOME to another drive"
    }
}
else {
    Add-CheckResult -Check "Disk space ($driveRoot)" -Status "FAIL" -Observed "unable to query DriveInfo" -Expected ">= 15 GB free" `
        -Fix "Check drive availability manually"
}

# 9. RAM (>= 16 GB recommended)
$ramGb = $null
try {
    Add-Type -AssemblyName Microsoft.VisualBasic -ErrorAction Stop
    $totalBytes = (New-Object Microsoft.VisualBasic.Devices.ComputerInfo).TotalPhysicalMemory
    $ramGb = [math]::Round($totalBytes / 1GB, 2)
}
catch {
    try {
        $cs = Get-CimInstance Win32_ComputerSystem -ErrorAction Stop
        $ramGb = [math]::Round($cs.TotalPhysicalMemory / 1GB, 2)
    }
    catch {
        $ramGb = $null
    }
}

if ($null -ne $ramGb) {
    if ($ramGb -ge 15.5) {
        Add-CheckResult -Check "RAM" -Status "PASS" -Observed "${ramGb} GB" -Expected ">= 16 GB recommended"
    }
    else {
        Add-CheckResult -Check "RAM" -Status "WARN" -Observed "${ramGb} GB" -Expected ">= 16 GB recommended" `
            -Fix "Close heavy apps during Docling/reranker runs, keep reranker candidate count/max_length small, or upgrade RAM"
    }
}
else {
    Add-CheckResult -Check "RAM" -Status "WARN" -Observed "unable to query RAM" -Expected ">= 16 GB recommended" `
        -Fix "Verify physical RAM in Windows Settings > System > About"
}

# 10. PYTHONUTF8
$procUtf8 = $env:PYTHONUTF8
$userUtf8 = [Environment]::GetEnvironmentVariable("PYTHONUTF8", "User")
$machUtf8 = [Environment]::GetEnvironmentVariable("PYTHONUTF8", "Machine")
$persistUtf8 = ($userUtf8 -eq "1") -or ($machUtf8 -eq "1")
if ($procUtf8 -eq "1" -and $persistUtf8) {
    Add-CheckResult -Check "PYTHONUTF8" -Status "PASS" -Observed "process=1, persistent=1" -Expected "1 (process + persistent)"
}
else {
    $obs = "process=$(if ($procUtf8) { $procUtf8 } else { '<unset>' }), user=$(if ($userUtf8) { $userUtf8 } else { '<unset>' }), machine=$(if ($machUtf8) { $machUtf8 } else { '<unset>' })"
    Add-CheckResult -Check "PYTHONUTF8" -Status "FAIL" -Observed $obs -Expected "1 (process + persistent)" `
        -Fix 'Run: setx PYTHONUTF8 1; $env:PYTHONUTF8 = "1"'
}

# 11. Long paths (Windows OS + Git)
$winLongPath = $null
try {
    $reg = Get-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem" -Name "LongPathsEnabled" -ErrorAction Stop
    $winLongPath = $reg.LongPathsEnabled
}
catch {
    $winLongPath = $null
}

$gitLongPath = $null
if ($gitCmd) {
    Push-Location $RepoRoot
    try {
        if (Test-Path (Join-Path $RepoRoot ".git")) {
            $gitLongPath = (& $gitCmd.Source config --get core.longpaths 2>$null | Out-String).Trim()
        }
        else {
            $gitLongPath = (& $gitCmd.Source config --global --get core.longpaths 2>$null | Out-String).Trim()
        }
    }
    finally {
        Pop-Location
    }
}

if ($winLongPath -eq 1 -and $gitLongPath -eq "true") {
    Add-CheckResult -Check "Long paths (Win + Git)" -Status "PASS" -Observed "Win LongPathsEnabled=1, git core.longpaths=true" -Expected "Win=1 and git=true"
}
else {
    $winObs = if ($null -ne $winLongPath) { $winLongPath } else { "<unknown>" }
    $gitObs = if ([string]::IsNullOrWhiteSpace($gitLongPath)) { "<unset>" } else { $gitLongPath }
    Add-CheckResult -Check "Long paths (Win + Git)" -Status "FAIL" `
        -Observed "Win LongPathsEnabled=$winObs, git core.longpaths=$gitObs" `
        -Expected "Win=1 and git=true" `
        -Fix 'Run in elevated PowerShell: Set-ItemProperty HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem -Name LongPathsEnabled -Value 1; and: git config --global core.longpaths true'
}

# Print formatted pass/fail table
Write-Host ""
Write-Host "Filing Analyst - Windows Environment Check ($RepoRoot)"
Write-Host ("=" * 110)
Write-Host ("{0,-26} | {1,-6} | {2,-42} | {3}" -f "Check", "Status", "Observed", "Expected")
Write-Host ("{0}-+-{1}-+-{2}-+-{3}" -f ("-" * 26), ("-" * 6), ("-" * 42), ("-" * 28))
foreach ($r in $Results) {
    $obsShort = if ($r.Observed.Length -gt 42) { $r.Observed.Substring(0, 39) + "..." } else { $r.Observed }
    Write-Host ("{0,-26} | {1,-6} | {2,-42} | {3}" -f $r.Check, $r.Status, $obsShort, $r.Expected)
}
Write-Host ("=" * 110)

$nonPass = $Results | Where-Object { $_.Status -ne "PASS" }
if ($nonPass.Count -gt 0) {
    Write-Host ""
    Write-Host "Details & fixes for warnings/failing checks:"
    foreach ($item in $nonPass) {
        Write-Host ("  * [{0}] {1}: {2}" -f $item.Status, $item.Check, $item.Observed)
        Write-Host ("    Fix: {0}" -f $item.Fix)
    }
}

$passCount = @($Results | Where-Object { $_.Status -eq "PASS" }).Count
$warnCount = @($Results | Where-Object { $_.Status -eq "WARN" }).Count
$failCount = @($Results | Where-Object { $_.Status -eq "FAIL" }).Count
$totalCount = $Results.Count
Write-Host ""
Write-Host ("Summary: {0}/{1} passed, {2} warning(s), {3} failed." -f $passCount, $totalCount, $warnCount, $failCount)
Write-Host ""

if ($failCount -gt 0) {
    exit 1
}
exit 0
