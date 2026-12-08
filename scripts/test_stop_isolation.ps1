# Exercise the actual stop script with fake listeners; never stop real services.
$ErrorActionPreference = 'Stop'
$global:stopIsolationListeners = @(
    [pscustomobject]@{ LocalPort = 3000; OwningProcess = 101 },
    [pscustomobject]@{ LocalPort = 8000; OwningProcess = 102 },
    [pscustomobject]@{ LocalPort = 3001; OwningProcess = 201 },
    [pscustomobject]@{ LocalPort = 8001; OwningProcess = 202 },
    [pscustomobject]@{ LocalPort = 3002; OwningProcess = 301 },
    [pscustomobject]@{ LocalPort = 8002; OwningProcess = 302 },
    [pscustomobject]@{ LocalPort = 3003; OwningProcess = 401 },
    [pscustomobject]@{ LocalPort = 8003; OwningProcess = 402 }
)
function Get-NetTCPConnection { param($State, $ErrorAction) $global:stopIsolationListeners }
function Stop-Process {
    param($Id, [switch]$Force, $ErrorAction)
    if ($Id -notin @(101, 102)) { throw "Stopped another instance: $Id" }
    $global:stopIsolationListeners = @($global:stopIsolationListeners | Where-Object { $_.OwningProcess -ne $Id })
}
function Start-Sleep { param($Seconds) }
& (Join-Path $PSScriptRoot 'clean_ports.ps1')
if (($global:stopIsolationListeners.LocalPort -join ',') -ne '3001,8001,3002,8002,3003,8003') { throw 'Instance isolation failed' }
Write-Host 'PASS: self-use stop preserves test and design listeners.'
