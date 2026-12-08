# Starts a parallel test instance on :3003/:8003 without touching the
# default :3000/:8000 instance or its frontend\.next build directory.

param(
    [switch]$SkipFrontend,
    [switch]$ResetDatabase,
    [int]$HealthWaitSeconds = 60
)

$ErrorActionPreference = 'Stop'
$Root = Resolve-Path (Join-Path $PSScriptRoot '..')
Set-Location $Root
$BackendPort = 8003
$FrontendPort = 3003
$testRuntimeDir = Join-Path $Root 'data\test-runtime\sku-mapping-realtest-20261031'
$sourceDatabase = Join-Path $Root 'data\tasks.db'
$testDatabase = Join-Path $testRuntimeDir 'tasks.db'

function Stop-ListenersOnPort {
    param([int[]]$Ports)

    # Deliberately act only on the exact listener PIDs for the requested
    # test ports. Do not use the shared runtime record or stop process trees:
    # either could terminate the already-running default instance.
    $listenerPids = @(
        Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
            Where-Object { $_.LocalPort -in $Ports } |
            Select-Object -ExpandProperty OwningProcess -Unique
    )

    foreach ($listenerPid in $listenerPids) {
        Write-Host "  stopping listener PID=$listenerPid on test port"
        Stop-Process -Id $listenerPid -Force -ErrorAction Stop
    }

    if ($listenerPids.Count -gt 0) {
        Start-Sleep -Seconds 1
    }

    $remainingPorts = @(
        Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
            Where-Object { $_.LocalPort -in $Ports } |
            Select-Object -ExpandProperty LocalPort -Unique
    )
    if ($remainingPorts.Count -gt 0) {
        throw "Test ports are still occupied: $($remainingPorts -join ', ')"
    }
}

Write-Host '========================================'
Write-Host '  Lark Field Value System - Test Startup'
Write-Host '========================================'
$testPorts = if ($SkipFrontend) { @($BackendPort) } else { @($FrontendPort, $BackendPort) }
Write-Host "[1/3] Releasing test ports: $($testPorts -join ', ') ..."
Write-Host "      Runtime directory: $testRuntimeDir"
Stop-ListenersOnPort -Ports $testPorts

New-Item -ItemType Directory -Path $testRuntimeDir -Force | Out-Null
if ($ResetDatabase -or -not (Test-Path -LiteralPath $testDatabase)) {
    if (-not (Test-Path -LiteralPath $sourceDatabase)) {
        throw "Source database not found: $sourceDatabase"
    }

    Write-Host '      Creating an isolated SQLite snapshot for the test backend ...'
    $snapshotScript = @'
import sqlite3
import sys

source_path, target_path = sys.argv[1:3]
with sqlite3.connect(source_path) as source, sqlite3.connect(target_path) as target:
    source.backup(target)
'@
    $snapshotScript | uv.exe run --no-sync python - $sourceDatabase $testDatabase
    if ($LASTEXITCODE -ne 0) {
        throw 'Failed to create the isolated test database snapshot.'
    }
}
$databaseUrl = "sqlite:///$($testDatabase.Replace('\', '/'))"
$backendEnvironment = @{
    DATABASE_URL = $databaseUrl
    TASKS_DIR = (Join-Path $testRuntimeDir 'tasks')
    EXPORTS_DIR = (Join-Path $testRuntimeDir 'exports')
}
$imageQueuePath = Join-Path $testRuntimeDir 'lark-image-queue.json'
if (Test-Path -LiteralPath $imageQueuePath) {
    $imageQueue = Get-Content -Raw -LiteralPath $imageQueuePath | ConvertFrom-Json -AsHashtable
    foreach ($key in @('BASE', 'TABLE', 'SOURCE_TASK', 'REVIEW_URL', 'INTERVAL', 'AUTO_PUBLISH', 'REPORT_SOURCE_STATUS')) {
        $name = "LARK_IMAGE_QUEUE_$key"
        if ($imageQueue.Contains($name) -and $null -eq [Environment]::GetEnvironmentVariable($name)) {
            $backendEnvironment[$name] = [string]$imageQueue[$name]
        }
    }
}

$backendDir = Join-Path $Root 'backend'
$uvExe = (Get-Command 'uv.exe' -ErrorAction Stop).Source
Write-Host "[2/3] Starting test backend (uvicorn :$BackendPort) ..."
$backendProcess = Start-Process -FilePath $uvExe `
    -ArgumentList @('run', '--no-sync', 'uvicorn', 'main:app', '--host', '0.0.0.0', '--port', [string]$BackendPort) `
    -Environment $backendEnvironment `
    -WindowStyle Hidden -WorkingDirectory $backendDir -PassThru

if (-not $SkipFrontend) {
    $frontendDir = Join-Path $Root 'frontend'
    $nodeExe = (Get-Command 'node.exe' -ErrorAction Stop).Source
    $nextCli = Join-Path $frontendDir 'node_modules\next\dist\bin\next'
    Write-Host "[3/3] Starting test frontend (next dev :$FrontendPort) ..."
    $frontendProcess = Start-Process -FilePath $nodeExe `
        -ArgumentList @($nextCli, 'dev', '--port', [string]$FrontendPort) `
        -Environment @{
            NEXT_DIST_DIR = '.next-test'
        } `
        -WindowStyle Hidden -WorkingDirectory $frontendDir -PassThru
} else {
    Write-Host '[3/3] Skip frontend (-SkipFrontend)'
}

$healthUrl = "http://127.0.0.1:$BackendPort/health"
Write-Host "[Wait] backend /health, max ${HealthWaitSeconds}s ..."
$ok = $false
$maxTries = [int][math]::Ceiling($HealthWaitSeconds / 2)
for ($i = 1; $i -le $maxTries; $i++) {
    try {
        if ((Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 $healthUrl).StatusCode -eq 200) {
            $ok = $true
            break
        }
    } catch {}
    Start-Sleep -Seconds 2
}

Write-Host ''
Write-Host '========================================'
if ($ok) {
    Write-Host '  TEST STARTUP COMPLETE'
} else {
    Write-Host '  TEST STARTUP INCOMPLETE - check processes on test ports'
}
Write-Host '========================================'
Write-Host "  Test frontend: http://localhost:$FrontendPort"
Write-Host "  Test backend:  http://localhost:$BackendPort"
Write-Host "  Test API docs: http://localhost:$BackendPort/docs"
Write-Host "  Test database: $testDatabase"

if (-not $ok) { exit 1 }
