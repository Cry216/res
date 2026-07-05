[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\.."))
$PythonPath = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$RunBotPath = Join-Path $RepoRoot "run_bot.py"
$EnvPath = Join-Path $RepoRoot ".env"

if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
    throw "Virtualenv Python not found: $PythonPath"
}
if (-not (Test-Path -LiteralPath $RunBotPath -PathType Leaf)) {
    throw "Bot entry point not found: $RunBotPath"
}

$pythonPathEntries = @($RepoRoot, (Join-Path $RepoRoot "src"))
if (-not [string]::IsNullOrWhiteSpace($env:PYTHONPATH)) {
    $pythonPathEntries += $env:PYTHONPATH
}
$env:PYTHONPATH = $pythonPathEntries -join [System.IO.Path]::PathSeparator

Set-Location -LiteralPath $RepoRoot

Write-Host "[commercial] repo_root=$RepoRoot"
Write-Host "[commercial] python=$PythonPath"
Write-Host "[commercial] env_file=$EnvPath"
Write-Host "[commercial] database_default=$(Join-Path $RepoRoot 'commercial_app.db')"
Write-Host "[commercial] browser_profile_default=$(Join-Path $RepoRoot 'browser_profiles_commercial')"
Write-Host "[commercial] owner_log_default=$(Join-Path $RepoRoot 'data_commercial\local_owner_logs.db')"
Write-Host "[commercial] exports_default=$(Join-Path $RepoRoot 'exports_commercial')"
Write-Host "[commercial] PYTHONPATH=$($env:PYTHONPATH)"

& $PythonPath $RunBotPath
exit $LASTEXITCODE
