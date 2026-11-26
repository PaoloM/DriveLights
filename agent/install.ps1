# Sets up the DriveLights agent on this PC and starts it at every boot.
# Run from an admin PowerShell in this folder:   .\install.ps1
# Remove it again with:                            .\install.ps1 -Uninstall

param([switch]$Uninstall)

$ErrorActionPreference = 'Stop'
$TaskName = 'DriveLights'
$here = $PSScriptRoot

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this from an admin PowerShell: SMART access and the scheduled task both need it.'
}

if ($Uninstall) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed the $TaskName task. The .venv folder and $env:ProgramData\DriveLights are left in place."
    return
}

if (-not (Test-Path 'C:\Program Files\smartmontools\bin\smartctl.exe')) {
    Write-Host 'Installing smartmontools...'
    winget install --id smartmontools.smartmontools -e --accept-source-agreements --accept-package-agreements
}

$python = (Get-Command py -ErrorAction SilentlyContinue).Source
$pyArgs = @('-3')
if (-not $python) { $python = (Get-Command python -ErrorAction Stop).Source; $pyArgs = @() }

$venv = Join-Path $here '.venv'
if (-not (Test-Path $venv)) {
    Write-Host 'Creating the Python environment...'
    & $python @pyArgs -m venv $venv
}
& (Join-Path $venv 'Scripts\python.exe') -m pip install --quiet --upgrade -r (Join-Path $here 'requirements.txt')

$config = Join-Path $here 'config.json'
if (-not (Test-Path $config)) { Copy-Item (Join-Path $here 'config.example.json') $config }

# Runs as SYSTEM at boot, so the lights work before anyone signs in.
$action = New-ScheduledTaskAction -Execute (Join-Path $venv 'Scripts\pythonw.exe') `
    -Argument "`"$(Join-Path $here 'drivelights.py')`"" -WorkingDirectory $here
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName

Write-Host "Installed and started the $TaskName task."
Write-Host "Log: $env:ProgramData\DriveLights\drivelights.log"
