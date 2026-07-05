[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$script:FailureCount = 0

function Write-Pass {
    param([Parameter(Mandatory = $true)][string]$Message)
    Write-Host "[PASS] $Message" -ForegroundColor Green
}

function Write-Fail {
    param([Parameter(Mandatory = $true)][string]$Message)
    $script:FailureCount += 1
    Write-Host "[FAIL] $Message" -ForegroundColor Red
}

function Write-SmokeWarning {
    param([Parameter(Mandatory = $true)][string]$Message)
    Write-Host "[WARN] $Message" -ForegroundColor Yellow
}

$RepoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\.."))
$PythonPath = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$RunBotPath = Join-Path $RepoRoot "run_bot.py"
$EnvPath = Join-Path $RepoRoot ".env"
$ProfilePath = Join-Path $RepoRoot "browser_profiles_commercial"
$DatabasePath = Join-Path $RepoRoot "commercial_app.db"

Set-Location -LiteralPath $RepoRoot
Write-Host "Commercial VPS smoke check (no Chrome is started)"
Write-Host "repo_root=$RepoRoot"

try {
    $commitHash = (& git rev-parse HEAD 2>$null).Trim()
    if ($LASTEXITCODE -eq 0 -and $commitHash) {
        Write-Pass "git_commit=$commitHash"
    }
    else {
        Write-Fail "Unable to read the current Git commit hash."
    }
}
catch {
    Write-Fail "Unable to run Git: $($_.Exception.Message)"
}

if (Test-Path -LiteralPath $PythonPath -PathType Leaf) {
    Write-Pass ".venv Python exists: $PythonPath"
}
else {
    Write-Fail ".venv Python is missing: $PythonPath"
}

if (Test-Path -LiteralPath $RunBotPath -PathType Leaf) {
    Write-Pass "run_bot.py exists."
}
else {
    Write-Fail "run_bot.py is missing."
}

if (Test-Path -LiteralPath $EnvPath -PathType Leaf) {
    Write-Pass ".env exists."
}
else {
    Write-SmokeWarning ".env is missing; copy .env.example to .env and set production secrets before start."
}

if (Test-Path -LiteralPath $ProfilePath -PathType Container) {
    Write-Pass "browser_profiles_commercial exists."
}
else {
    Write-SmokeWarning "browser_profiles_commercial is missing; a fresh deployment will require the existing manual login/profile setup."
}

if (Test-Path -LiteralPath $DatabasePath -PathType Leaf) {
    Write-Pass "commercial_app.db exists."
}
else {
    Write-SmokeWarning "commercial_app.db is missing; confirm this is a fresh deployment before start."
}

$redisConfigured = -not [string]::IsNullOrWhiteSpace($env:REDIS_URL)
if (-not $redisConfigured -and (Test-Path -LiteralPath $EnvPath -PathType Leaf)) {
    $redisLine = Get-Content -LiteralPath $EnvPath |
        Where-Object { $_ -match '^\s*REDIS_URL\s*=\s*\S+' } |
        Select-Object -First 1
    $redisConfigured = $null -ne $redisLine
}
if ($redisConfigured) {
    Write-Pass "REDIS_URL is present in the process environment or .env."
}
else {
    Write-SmokeWarning "REDIS_URL is not present in the process environment or .env."
}

$ignoredRuntimePaths = @(
    ".env",
    "commercial_app.db",
    "commercial_app.db-wal",
    "browser_profiles_commercial/.smoke-ignore-check",
    "data_commercial/local_owner_logs.db",
    "exports_commercial/.smoke-ignore-check",
    "data/diagnostics/.smoke-ignore-check",
    "backups/.smoke-ignore-check"
)

foreach ($runtimePath in $ignoredRuntimePaths) {
    & git check-ignore -q -- $runtimePath
    if ($LASTEXITCODE -eq 0) {
        Write-Pass "Git ignores $runtimePath"
    }
    else {
        Write-Fail "Git does not ignore $runtimePath"
    }
}

if ($script:FailureCount -gt 0) {
    Write-Host "Smoke check failed: $($script:FailureCount) required check(s) failed." -ForegroundColor Red
    exit 1
}

Write-Host "Smoke check passed with no required failures. Review any warnings before start." -ForegroundColor Green
exit 0
