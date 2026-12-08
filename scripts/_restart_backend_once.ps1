$ErrorActionPreference = 'Stop'
$codeRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$backendDir = Join-Path $codeRoot 'backend'
$runtimePath = Join-Path $codeRoot 'data/runtime/processes.json'
$logDir = Join-Path $codeRoot 'data/runtime/logs'
$runtime = Get-Content -LiteralPath $runtimePath -Raw | ConvertFrom-Json
$listeners = @(Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue)
foreach ($listener in $listeners) {
    $process = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
    if (-not $process -or $process.CommandLine -notlike "*$backendDir*uvicorn*main:app*--port 8000*") {
        throw "拒绝停止无法确认归属的 8000 端口进程：PID=$($listener.OwningProcess)"
    }
    Stop-Process -Id $listener.OwningProcess -Force
}
$deadline = (Get-Date).AddSeconds(15)
while ((Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue) -and (Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 250
}
if (Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue) {
    throw '后端旧进程未释放 8000 端口。'
}
$started = Start-Process -FilePath (Get-Command uv.exe -ErrorAction Stop).Source `
    -ArgumentList @('run', '--no-sync', 'uvicorn', 'main:app', '--host', '0.0.0.0', '--port', '8000') `
    -WorkingDirectory $backendDir -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput (Join-Path $logDir 'backend.out.log') `
    -RedirectStandardError (Join-Path $logDir 'backend.err.log')
$healthy = $false
$deadline = (Get-Date).AddSeconds(45)
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 500
    try {
        if ((Invoke-RestMethod -Uri 'http://127.0.0.1:8000/health' -TimeoutSec 2).status -eq 'healthy') {
            $healthy = $true
            break
        }
    } catch {
        if ($started.HasExited) { break }
    }
}
if (-not $healthy) { throw '后端重启后健康检查失败。' }
$listener = Get-NetTCPConnection -LocalPort 8000 -State Listen | Select-Object -First 1
$runtime.backend_pid = $listener.OwningProcess
$runtime.started_at = [DateTimeOffset]::UtcNow.ToString('o')
$runtime | ConvertTo-Json | Set-Content -LiteralPath $runtimePath -Encoding UTF8
Write-Host "后端已重启，PID=$($listener.OwningProcess)；前端未重启。"
