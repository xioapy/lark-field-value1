# Stop only the selected instance; never sweep project process trees or build files.
param(
    [int[]]$Ports = @(8000, 3000),
    [int]$WaitSeconds = 2
)
$ErrorActionPreference = 'Stop'
$listeners = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalPort -in $Ports } | Select-Object -ExpandProperty OwningProcess -Unique)
foreach ($listener in $listeners) {
    Write-Host "Stopping listener PID=$listener on selected ports $($Ports -join ', ')"
    Stop-Process -Id $listener -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds $WaitSeconds
$remaining = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalPort -in $Ports })
if ($remaining.Count) { throw "Listeners remain on ports: $($remaining.LocalPort -join ', ')" }
Write-Host 'Selected instance stopped.'
