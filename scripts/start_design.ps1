# Stable design viewer. Publishing is explicit; normal startup reuses the saved release.
param([switch]$Publish)
$ErrorActionPreference = 'Stop'
$codeRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$gitDirectory = (& git -C $codeRoot rev-parse --path-format=absolute --git-common-dir).Trim()
if ($LASTEXITCODE -ne 0) { throw 'Cannot locate the primary checkout.' }
$sourceRoot = Split-Path $gitDirectory -Parent
$runtime = Join-Path $sourceRoot 'data/design-runtime'
$releaseRecord = Join-Path $runtime 'release.json'
$database = Join-Path $sourceRoot 'data/tasks.db'
if (-not (Test-Path -LiteralPath $database)) { throw "Reviewed database not found: $database" }
New-Item -ItemType Directory -Path $runtime -Force | Out-Null

function Copy-RuntimeTree([string]$From, [string]$To) {
    & robocopy $From $To /E /R:1 /W:1 /NFL /NDL /NP /NJH /NJS /XD __pycache__ | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "Copy failed: $From" }
}

function Wait-DesignHttp([string]$Url, [System.Diagnostics.Process]$Process) {
    $deadline = (Get-Date).AddSeconds(60)
    while ((Get-Date) -lt $deadline) {
        if ($Process.HasExited) { throw "Service exited; see logs under $runtime" }
        try {
            if ((Invoke-WebRequest -Uri $Url -TimeoutSec 2).StatusCode -eq 200) { return }
        } catch {}
        Start-Sleep -Seconds 1
    }
    throw "Service did not become ready: $Url"
}

$record = if (Test-Path -LiteralPath $releaseRecord) { Get-Content -LiteralPath $releaseRecord -Raw | ConvertFrom-Json } else { $null }
if (-not $Publish -and $record) {
    try {
        $health = Invoke-RestMethod 'http://127.0.0.1:8002/health' -TimeoutSec 2
        $front = Invoke-WebRequest 'http://127.0.0.1:3002/detail-catalog' -TimeoutSec 2
        if ($health.mode -eq 'design' -and $front.StatusCode -eq 200) {
            Write-Host 'Design viewer is already running at :3002. No restart needed.'
            exit 0
        }
    } catch {}
}

if ($Publish -or -not $record) {
    $revision = (& git -C $codeRoot rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0) { throw 'Cannot resolve release revision.' }
    $release = Join-Path $runtime ("releases/" + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + $revision.Substring(0, 8))
    New-Item -ItemType Directory -Path $release -ErrorAction Stop | Out-Null
    $archive = Join-Path $release 'source.zip'
    & git -C $codeRoot archive --format=zip "--output=$archive" HEAD backend frontend
    if ($LASTEXITCODE -ne 0) { throw 'Cannot export committed code.' }
    Expand-Archive -LiteralPath $archive -DestinationPath $release
    Write-Host 'Preparing an independent release; existing services keep running...'
    Copy-RuntimeTree (Join-Path $sourceRoot 'backend/.venv') (Join-Path $release 'backend/.venv')
    # Editable installs otherwise retain an import path back into the development checkout.
    $editablePath = Join-Path $release 'backend/.venv/Lib/site-packages/_editable_impl_lark_field_value.pth'
    if (Test-Path -LiteralPath $editablePath) {
        Set-Content -LiteralPath $editablePath -Value (Join-Path $release 'backend') -Encoding UTF8
    }
    Copy-RuntimeTree (Join-Path $sourceRoot 'frontend/node_modules') (Join-Path $release 'frontend/node_modules')
    $buildEnv = @{
        NEXT_PUBLIC_DESIGN_VIEWER = 'true'
        NEXT_PUBLIC_API_URL = ''
        NEXT_DIST_DIR = '.next'
    }
    $build = Start-Process -FilePath (Get-Command node.exe).Source `
        -ArgumentList @('node_modules/next/dist/bin/next', 'build') `
        -WorkingDirectory (Join-Path $release 'frontend') -Environment $buildEnv `
        -RedirectStandardOutput (Join-Path $release 'build.out.log') `
        -RedirectStandardError (Join-Path $release 'build.err.log') -WindowStyle Hidden -PassThru
    $build.WaitForExit()
    if ($build.ExitCode -ne 0) { throw "Build failed; current services are unchanged. See $release/build.err.log" }
    $standalone = Join-Path $release 'frontend/.next/standalone'
    if (-not (Test-Path -LiteralPath (Join-Path $standalone 'server.js'))) { throw 'Standalone server was not built.' }
    Copy-RuntimeTree (Join-Path $release 'frontend/.next/static') (Join-Path $standalone '.next/static')
    if (Test-Path -LiteralPath (Join-Path $release 'frontend/public')) {
        Copy-RuntimeTree (Join-Path $release 'frontend/public') (Join-Path $standalone 'public')
    }
    $record = @{ release = $release; revision = $revision }
}

$release = $record.release
$backend = Join-Path $release 'backend'
$standalone = Join-Path $release 'frontend/.next/standalone'
if (-not (Test-Path -LiteralPath (Join-Path $backend 'design_app.py')) -or
    -not (Test-Path -LiteralPath (Join-Path $standalone 'server.js'))) { throw 'Saved release is incomplete; publish again.' }

# Only these two exact ports belong to the design viewer; never stop :3000/:8000.
$listeners = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalPort -in @(3002, 8002) } | Select-Object -ExpandProperty OwningProcess -Unique)
foreach ($listener in $listeners) { Stop-Process -Id $listener -Force }
$backendProcess = $null
$frontendProcess = $null
try {
    $backendProcess = Start-Process -FilePath (Get-Command uv.exe).Source `
        -ArgumentList @('run', '--no-sync', 'uvicorn', 'design_app:app', '--host', '0.0.0.0', '--port', '8002') `
        -WorkingDirectory $backend -WindowStyle Hidden -PassThru `
        -Environment @{
            DATABASE_URL = ('sqlite:///file:' + $database.Replace('\', '/') + '?mode=ro&uri=true')
            TASKS_DIR = (Join-Path $sourceRoot 'data/tasks')
        } `
        -RedirectStandardOutput (Join-Path $runtime 'backend.out.log') `
        -RedirectStandardError (Join-Path $runtime 'backend.err.log')
    Wait-DesignHttp 'http://127.0.0.1:8002/health' $backendProcess
    $frontendProcess = Start-Process -FilePath (Get-Command node.exe).Source `
        -ArgumentList @('server.js') -WorkingDirectory $standalone -WindowStyle Hidden -PassThru `
        -Environment @{ PORT = '3002'; HOSTNAME = '0.0.0.0' } `
        -RedirectStandardOutput (Join-Path $runtime 'frontend.out.log') `
        -RedirectStandardError (Join-Path $runtime 'frontend.err.log')
    Wait-DesignHttp 'http://127.0.0.1:3002/detail-catalog' $frontendProcess
    $record | ConvertTo-Json | Set-Content -LiteralPath $releaseRecord -Encoding UTF8
    Write-Host "Design viewer ready: http://localhost:3002/detail-catalog (revision $($record.revision))"
    Write-Host 'Reviewed data refreshes automatically. Use publish_design.bat only to update the code.'
} catch {
    foreach ($started in @($backendProcess, $frontendProcess)) {
        if ($started -and -not $started.HasExited) { Stop-Process -Id $started.Id -Force -ErrorAction SilentlyContinue }
    }
    throw
}
exit 0
