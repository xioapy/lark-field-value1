param(
    [ValidateSet('Configure', 'Run', 'Install', 'Uninstall')][string]$Action = 'Run',
    [string]$ServerIP
)
$ErrorActionPreference = 'Stop'
$codeRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$stateDirectory = Join-Path $codeRoot 'data/design-sync'
$configPath = Join-Path $stateDirectory 'config.json'
$taskName = 'LarkFieldQuerySync'

if ($Action -in @('Install', 'Uninstall')) {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw '安装或卸载开机同步任务需要管理员权限，请右键以管理员身份运行对应 bat。'
    }
}
if ($Action -eq 'Configure' -or ($Action -eq 'Install' -and -not (Test-Path -LiteralPath $configPath))) {
    if (-not $ServerIP) { $ServerIP = Read-Host '请输入部署服务器 IPv4 地址（不含端口）' }
    $address = $null
    if (-not [Net.IPAddress]::TryParse($ServerIP, [ref]$address) -or $address.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork -or $address.ToString() -ne $ServerIP) {
        throw '请输入完整 IPv4 地址，例如 192.168.1.200。'
    }
    $commonGit = (& git -C $codeRoot rev-parse --path-format=absolute --git-common-dir).Trim()
    if ($LASTEXITCODE -ne 0) { throw '无法定位主工作区。请在项目目录运行配置脚本。' }
    $sourceRoot = Split-Path $commonGit -Parent
    New-Item -ItemType Directory -Path $stateDirectory -Force | Out-Null
    @{
        serverIP = $ServerIP
        database = Join-Path $sourceRoot 'data/tasks.db'
        tasksDir = Join-Path $sourceRoot 'data/tasks'
        uvPath = (Get-Command uv.exe -ErrorAction Stop).Source
    } | ConvertTo-Json | Set-Content -LiteralPath $configPath -Encoding UTF8
    Write-Host "配置完成：http://${ServerIP}:3002/detail-catalog"
    if ($Action -eq 'Configure') { exit 0 }
}
if ($Action -eq 'Install') {
    $pwshPath = (Get-Command pwsh.exe).Source
    $scheduledAction = New-ScheduledTaskAction -Execute $pwshPath -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Action Run" -WorkingDirectory $codeRoot
    $triggers = @(
        (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)),
        (New-ScheduledTaskTrigger -AtStartup)
    )
    $taskSettings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $taskName -Action $scheduledAction -Trigger $triggers -Settings $taskSettings -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
    Start-ScheduledTask -TaskName $taskName
    Write-Host "已安装每分钟检查及开机补同步任务：$taskName"
    exit 0
}
if ($Action -eq 'Uninstall') {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Host '已移除自动同步任务。'
    exit 0
}
if (-not (Test-Path -LiteralPath $configPath)) { throw '请先运行 configure_design_sync.bat，填写服务器 IP。' }
$configuration = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
if (-not (Test-Path -LiteralPath $configuration.database)) { throw '本机审核数据库不存在。' }
Push-Location (Join-Path $codeRoot 'backend')
try {
    & $configuration.uvPath run --no-sync python design_sync.py --server-ip $configuration.serverIP --database $configuration.database --tasks-dir $configuration.tasksDir --state-dir $stateDirectory
    $syncExitCode = $LASTEXITCODE
} finally { Pop-Location }
exit $syncExitCode
