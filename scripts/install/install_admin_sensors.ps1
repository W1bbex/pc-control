$ErrorActionPreference = "Stop"

$installDir = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$hardwareDir = Join-Path $installDir "hardware"
$collector = if (Test-Path "$hardwareDir\sensors\AdminSensorCollector.exe") { "$hardwareDir\sensors\AdminSensorCollector.exe" } else { "$hardwareDir\AdminSensorCollector.exe" }
if (-not (Test-Path -LiteralPath $collector)) {
    Write-Error "AdminSensorCollector executable not found at '$collector'. Run scripts\install\download_hardware_tools.ps1 first to fetch and verify hardware binaries."
    exit 1
}
$snapshot = Join-Path $installDir "data\admin-sensors.json"
$snapshotDir = Split-Path -Parent $snapshot
if (-not (Test-Path -LiteralPath $snapshotDir)) {
    New-Item -ItemType Directory -Force -Path $snapshotDir | Out-Null
}
$taskName = "PC Control Hardware Sensors (User)"
$identity = "$env:USERDOMAIN\$env:USERNAME"

$action = New-ScheduledTaskAction `
    -Execute $collector `
    -Argument ('"' + $snapshot + '"')
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity
$principal = New-ScheduledTaskPrincipal `
    -UserId $identity `
    -LogonType Interactive `
    -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description "Read-only hardware sensors for PC CONTROL" `
    -Force | Out-Null

Start-ScheduledTask -TaskName $taskName
