[CmdletBinding()]
param(
    [switch]$IncludeBrowserProfile
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\.."))
$Timestamp = Get-Date -Format "yyyyMMdd_HHmmssfff"
$BackupRoot = Join-Path $RepoRoot "backups"
$BackupPath = Join-Path $BackupRoot "commercial_runtime_$Timestamp"

Set-Location -LiteralPath $RepoRoot
New-Item -ItemType Directory -Path $BackupPath -Force | Out-Null

Write-Host "Stop the bot and Chrome before backing up SQLite databases or browser profiles."
Write-Host "backup_path=$BackupPath"

function Copy-RuntimeFile {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$RelativeDestination
    )

    if (-not (Test-Path -LiteralPath $Source -PathType Leaf)) {
        Write-Host "[SKIP] Missing file: $Source" -ForegroundColor Yellow
        return
    }

    $Destination = Join-Path $BackupPath $RelativeDestination
    $DestinationDirectory = Split-Path -Parent $Destination
    New-Item -ItemType Directory -Path $DestinationDirectory -Force | Out-Null
    Copy-Item -LiteralPath $Source -Destination $Destination -Force
    Write-Host "[COPIED] $Source -> $Destination"
}

Copy-RuntimeFile -Source (Join-Path $RepoRoot "commercial_app.db") -RelativeDestination "commercial_app.db"
Copy-RuntimeFile -Source (Join-Path $RepoRoot "commercial_app.db-wal") -RelativeDestination "commercial_app.db-wal"
Copy-RuntimeFile -Source (Join-Path $RepoRoot "commercial_app.db-shm") -RelativeDestination "commercial_app.db-shm"
Copy-RuntimeFile -Source (Join-Path $RepoRoot "data_commercial\local_owner_logs.db") -RelativeDestination "data_commercial\local_owner_logs.db"
Copy-RuntimeFile -Source (Join-Path $RepoRoot ".env") -RelativeDestination ".env"

if ($IncludeBrowserProfile) {
    $ProfileSource = Join-Path $RepoRoot "browser_profiles_commercial"
    $ProfileDestination = Join-Path $BackupPath "browser_profiles_commercial"
    if (Test-Path -LiteralPath $ProfileSource -PathType Container) {
        Copy-Item -LiteralPath $ProfileSource -Destination $ProfileDestination -Recurse -Force
        Write-Host "[COPIED] $ProfileSource -> $ProfileDestination"
    }
    else {
        Write-Host "[SKIP] Missing browser profile directory: $ProfileSource" -ForegroundColor Yellow
    }
}
else {
    Write-Host "[SKIP] Browser profile not copied. Pass -IncludeBrowserProfile to include it explicitly."
}

Write-Host "Backup complete. No source files were changed or deleted."
Write-Host "backup_path=$BackupPath"
