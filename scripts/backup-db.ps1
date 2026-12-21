# Back up the local Jarvis Postgres database (Docker) to backups/.
# Run from any directory: .\scripts\backup-db.ps1
# Keeps the newest 14 backups and deletes older ones.
#
# Restore (replaces current data):
#   docker compose cp backups\<file>.dump db:/tmp/restore.dump
#   docker compose exec db pg_restore -U jarvis -d jarvis --clean --if-exists /tmp/restore.dump
#
# Run it daily with Task Scheduler: create a task whose action is
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -File "<repo>\scripts\backup-db.ps1"

$ErrorActionPreference = "Stop"
$keep = 14

$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot

$backupDir = Join-Path $repoRoot "backups"
New-Item -ItemType Directory -Force -Path $backupDir | Out-Null

$file = "jarvis-$(Get-Date -Format 'yyyy-MM-dd_HH-mm-ss').dump"

# Dump inside the container and copy the file out. Piping pg_dump through
# PowerShell would corrupt the binary output.
docker compose exec -T db pg_dump -U jarvis -d jarvis -Fc -f /tmp/backup.dump
if ($LASTEXITCODE -ne 0) { throw "pg_dump failed. Is the container running? (docker compose up -d)" }

docker compose cp db:/tmp/backup.dump (Join-Path $backupDir $file)
if ($LASTEXITCODE -ne 0) { throw "Copying the backup out of the container failed." }

docker compose exec -T db rm /tmp/backup.dump | Out-Null

Get-ChildItem $backupDir -Filter "jarvis-*.dump" |
    Sort-Object LastWriteTime -Descending |
    Select-Object -Skip $keep |
    Remove-Item

Write-Host "Backup written to backups\$file"
