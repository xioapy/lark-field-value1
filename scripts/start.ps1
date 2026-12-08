# One-click startup for lark-field-value: cleanup -> backend -> frontend -> health checks.
# Does NOT run E2E / Lark sync / Playwright. Run those separately:
#   backend\run_e2e_inject.py
#   backend\run_sync_test.py
#   backend\run_playwright_verify.py

param(
    [switch]$SkipFrontend,
    [ValidateRange(5, 300)]
    [int]$HealthWaitSeconds = 60,
    [ValidateRange(5, 300)]
    [int]$FrontendHealthWaitSeconds = 180,
    [ValidateRange(1, 65535)]
    [int]$BackendPort = 8000,
    [ValidateRange(1, 65535)]
    [int]$FrontendPort = 3000
)

$ErrorActionPreference = 'Stop'
$Root = Resolve-Path (Join-Path $PSScriptRoot '..')
Set-Location $Root

if ($BackendPort -ne 8000 -or $FrontendPort -ne 3000) {
    throw 'This project uses fixed ports: frontend http://localhost:3000 and backend http://localhost:8000.'
}

$BAR = '========================================'
$Tag = '  Lark Field Value System - One-click Startup'
$runtimeDir = Join-Path $Root 'data\runtime'
$logDir = Join-Path $runtimeDir 'logs'
$backendOutputLog = Join-Path $logDir 'backend.out.log'
$backendErrorLog = Join-Path $logDir 'backend.err.log'
$frontendOutputLog = Join-Path $logDir 'frontend.out.log'
$frontendErrorLog = Join-Path $logDir 'frontend.err.log'
$backendProcess = $null
$frontendProcess = $null

function Reset-LogFile([string]$Path) {
    Set-Content -LiteralPath $Path -Value '' -Encoding UTF8
}

function Show-LogTail([string]$Name, [string]$OutputLog, [string]$ErrorLog) {
    Write-Host "`n  $Name output: $OutputLog"
    foreach ($log in @($OutputLog, $ErrorLog)) {
        if (Test-Path -LiteralPath $log) {
            $lines = @(Get-Content -LiteralPath $log -Tail 30 -ErrorAction SilentlyContinue)
            if ($lines.Count -gt 0) {
                Write-Host "  --- $(Split-Path -Leaf $log) (last 30 lines) ---"
                $lines | ForEach-Object { Write-Host "  $_" }
            }
        }
    }
}

function Wait-ForHttpService(
    [string]$Name,
    [string]$Url,
    [System.Diagnostics.Process]$Process,
    [string]$OutputLog,
    [string]$ErrorLog,
    [int]$TimeoutSeconds,
    [int]$RequestTimeoutSeconds = 3
) {
    Write-Host "[Wait] $Name $Url, max ${TimeoutSeconds}s ..."
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $lastError = $null

    while ((Get-Date) -lt $deadline) {
        if ($Process.HasExited) {
            Show-LogTail -Name $Name -OutputLog $OutputLog -ErrorLog $ErrorLog
            throw "$Name exited early (PID $($Process.Id), exit code $($Process.ExitCode))."
        }

        try {
            $response = Invoke-WebRequest -UseBasicParsing -TimeoutSec $RequestTimeoutSeconds -Uri $Url
            if ($response.StatusCode -ge 200 -and $response.StatusCode -lt 400) {
                Write-Host "  OK $Name = $($response.StatusCode)"
                return
            }
            $lastError = "HTTP $($response.StatusCode)"
        } catch {
            $lastError = $_.Exception.Message
        }
        Start-Sleep -Seconds 1
    }

    Show-LogTail -Name $Name -OutputLog $OutputLog -ErrorLog $ErrorLog
    throw "$Name was not ready within ${TimeoutSeconds}s. Last check: $lastError"
}

function Stop-StartedProcess([System.Diagnostics.Process]$Process) {
    if ($null -eq $Process) { return }

    # uv and Next.js both spawn children. Stopping only Start-Process's PID
    # leaves their listening child processes alive after a failed startup.
    $snapshot = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)
    [int[]]$processTree = @($Process.Id)
    do {
        [int[]]$children = @(
            $snapshot |
                Where-Object { $_.ParentProcessId -in $processTree -and $_.ProcessId -notin $processTree } |
                Select-Object -ExpandProperty ProcessId
        )
        $processTree += $children
    } while ($children.Count -gt 0)

    [array]::Reverse($processTree)
    foreach ($processId in $processTree) {
        Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue
    }
}

function Stop-ListenersOnPort {
    param([int[]]$Ports)

    # Match start_test.ps1: only terminate the exact listeners that occupy
    # the ports required by this launcher. Do not use runtime records, sweep
    # project process trees, or clear the frontend cache.
    $listenerPids = @(
        Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
            Where-Object { $_.LocalPort -in $Ports } |
            Select-Object -ExpandProperty OwningProcess -Unique
    )

    foreach ($listenerPid in $listenerPids) {
        Write-Host "  stopping listener PID=$listenerPid on startup port"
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
        throw "Startup ports are still occupied: $($remainingPorts -join ', ')"
    }
}

Write-Host $BAR
Write-Host $Tag
Write-Host $BAR

try {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null

    # 1) Release only the ports this launcher needs, as start_test.ps1 does.
    $portsToRelease = @($BackendPort)
    if (-not $SkipFrontend) { $portsToRelease += $FrontendPort }
    Write-Host "[1/3] Releasing only startup ports :$($portsToRelease -join ' and :') ..."
    Stop-ListenersOnPort -Ports $portsToRelease
    Reset-LogFile $backendOutputLog
    Reset-LogFile $backendErrorLog
    if (-not $SkipFrontend) {
        Reset-LogFile $frontendOutputLog
        Reset-LogFile $frontendErrorLog
    }

    # 2) Start and verify backend.
    Write-Host (('[2/3] Starting backend (uvicorn :{0})...' -f $BackendPort))
    $backendDir = Join-Path $Root 'backend'
    $uvExe = (Get-Command 'uv.exe' -ErrorAction Stop).Source

    # A linked worktree should reuse the main checkout's uv environment.
    # In particular, an unpinned uv run can pick Python 3.14, which is not
    # supported by the project's Paddle GPU wheel.
    $gitCommonDir = (& git -C $Root rev-parse --path-format=absolute --git-common-dir 2>$null)
    if ($LASTEXITCODE -eq 0 -and $gitCommonDir) {
        $mainRoot = Split-Path -Parent $gitCommonDir.Trim()
        if ($mainRoot -ne $Root.Path) {
            $sharedVenv = Join-Path $mainRoot 'backend\.venv'
            if (Test-Path -LiteralPath (Join-Path $sharedVenv 'Scripts\python.exe')) {
                $env:UV_PROJECT_ENVIRONMENT = $sharedVenv
            }
        }
    }
    $backendProcess = Start-Process -FilePath $uvExe `
        -ArgumentList @('run', 'uvicorn', 'main:app', '--host', '0.0.0.0', '--port', [string]$BackendPort) `
        -WorkingDirectory $backendDir -RedirectStandardOutput $backendOutputLog `
        -RedirectStandardError $backendErrorLog -WindowStyle Hidden -PassThru
    Wait-ForHttpService -Name 'backend /health' -Url "http://127.0.0.1:$BackendPort/health" `
        -Process $backendProcess -OutputLog $backendOutputLog -ErrorLog $backendErrorLog `
        -TimeoutSeconds $HealthWaitSeconds

    # 3) Start and verify frontend unless explicitly skipped.
    if (-not $SkipFrontend) {
        Write-Host (('[3/3] Starting frontend (next dev :{0})...' -f $FrontendPort))
        $frontendDir = Join-Path $Root 'frontend'
        $nextCli = Join-Path $frontendDir 'node_modules\next\dist\bin\next'
        if (-not (Test-Path -LiteralPath $nextCli)) {
            throw "Next.js CLI was not found: $nextCli. Run scripts\\install.bat first."
        }
        $nodeExe = (Get-Command 'node.exe' -ErrorAction Stop).Source
        $frontendProcess = Start-Process -FilePath $nodeExe `
            -ArgumentList @($nextCli, 'dev', '--port', [string]$FrontendPort) `
            -WorkingDirectory $frontendDir -RedirectStandardOutput $frontendOutputLog `
            -RedirectStandardError $frontendErrorLog -WindowStyle Hidden -PassThru
        Wait-ForHttpService -Name 'frontend' -Url "http://127.0.0.1:$FrontendPort/" `
            -Process $frontendProcess -OutputLog $frontendOutputLog -ErrorLog $frontendErrorLog `
            -TimeoutSeconds $FrontendHealthWaitSeconds -RequestTimeoutSeconds 10
    } else {
        Write-Host '[3/3] Skip frontend (-SkipFrontend)'
    }

    $runtime = @{
        backend_pid = $backendProcess.Id
        frontend_pid = if ($frontendProcess) { $frontendProcess.Id } else { $null }
        backend_port = $BackendPort
        frontend_port = if ($SkipFrontend) { $null } else { $FrontendPort }
        backend_log = $backendOutputLog
        frontend_log = if ($SkipFrontend) { $null } else { $frontendOutputLog }
        started_at = [DateTimeOffset]::UtcNow.ToString('o')
    }
    $runtime | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $runtimeDir 'processes.json') -Encoding UTF8

    Write-Host "`n$BAR"
    Write-Host '  STARTUP COMPLETE'
    Write-Host $BAR
    Write-Host "`n  Frontend: http://localhost:$FrontendPort"
    Write-Host "  Backend:  http://localhost:$BackendPort"
    Write-Host "  API docs: http://localhost:$BackendPort/docs"
    Write-Host "  Logs:     $logDir"
} catch {
    Write-Host "`n$BAR"
    Write-Host '  STARTUP FAILED'
    Write-Host $BAR
    Write-Host "  $($_.Exception.Message)"
    if ($backendProcess) { Show-LogTail -Name 'backend' -OutputLog $backendOutputLog -ErrorLog $backendErrorLog }
    if ($frontendProcess) { Show-LogTail -Name 'frontend' -OutputLog $frontendOutputLog -ErrorLog $frontendErrorLog }
    Stop-StartedProcess $frontendProcess
    Stop-StartedProcess $backendProcess
    exit 1
}
