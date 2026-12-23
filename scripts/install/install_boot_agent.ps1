$ErrorActionPreference = "Stop"

$sourceDir = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$systemInstallDir = Join-Path $env:ProgramFiles "PCControl"
$programDataDir = Join-Path $env:ProgramData "PCControl"

$sourceHardwareDir = Join-Path $sourceDir "hardware"
$sourceDesktopPython = Join-Path $sourceDir ".venv\Scripts\pythonw.exe"
$desktopAgent = Join-Path $sourceDir "agent.py"
$sourceBootAgent = Join-Path $sourceDir "boot_agent.py"
$sourceTypePassword = Join-Path $sourceDir "scripts\type_password.py"
$sourceVenvDir = Join-Path $sourceDir ".venv"
$sourceCollector = if (Test-Path "$sourceHardwareDir\sensors\AdminSensorCollector.exe") {
    "$sourceHardwareDir\sensors\AdminSensorCollector.exe"
} else {
    "$sourceHardwareDir\AdminSensorCollector.exe"
}

$systemPython = Join-Path $systemInstallDir ".venv\Scripts\pythonw.exe"
$systemAgent = Join-Path $systemInstallDir "boot_agent.py"
$systemHardwareDir = Join-Path $systemInstallDir "hardware"
$systemCollector = if (Test-Path "$sourceHardwareDir\sensors\AdminSensorCollector.exe") {
    "$systemHardwareDir\sensors\AdminSensorCollector.exe"
} else {
    "$systemHardwareDir\AdminSensorCollector.exe"
}
$snapshot = Join-Path $programDataDir "admin-sensors.json"
$logPath = Join-Path $sourceDir "logs\boot-install.log"

New-Item -ItemType Directory -Force -Path (Split-Path $logPath) | Out-Null

foreach ($required in @(
    $sourceDesktopPython,
    $desktopAgent,
    $sourceBootAgent,
    $sourceTypePassword,
    $sourceCollector
)) {
    if (!(Test-Path -LiteralPath $required)) {
        throw "Required file not found: $required"
    }
}

# Resolve an interactive desktop user reliably even under SSH/WinRM.
$consoleUser = (Get-CimInstance Win32_ComputerSystem).UserName
if (-not $consoleUser) {
    $explorerProc = Get-CimInstance Win32_Process -Filter "Name='explorer.exe'" | Select-Object -First 1
    if ($explorerProc) {
        $owner = Invoke-CimMethod -InputObject $explorerProc -MethodName GetOwner
        if ($owner -and $owner.User) {
            $consoleUser = if ($owner.Domain) { "$($owner.Domain)\$($owner.User)" } else { $owner.User }
        }
    }
}
$currentUser = if ($consoleUser) { $consoleUser } else { $null }
if (-not $currentUser -or $currentUser -eq "NT AUTHORITY\SYSTEM") {
    throw "No interactive desktop user found. Run installer with an active user session or pass an explicit user."
}
$currentUserSid = (New-Object System.Security.Principal.NTAccount($currentUser)).Translate([System.Security.Principal.SecurityIdentifier]).Value

function Set-ProtectedReadOnlyAcl {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [switch]$IsDirectory,
        [string]$ReadSid = $null
    )
    $grants = if ($IsDirectory) {
        @("/inheritance:r", "/grant", "*S-1-5-18:(OI)(CI)F", "/grant", "*S-1-5-32-544:(OI)(CI)F", "/grant", "*S-1-5-32-545:(OI)(CI)RX")
    } else {
        @("/inheritance:r", "/grant", "*S-1-5-18:F", "/grant", "*S-1-5-32-544:F", "/grant", "*S-1-5-32-545:RX")
    }
    if ($ReadSid) {
        $grants += "/grant"
        $grants += if ($IsDirectory) { "*${ReadSid}:(OI)(CI)RX" } else { "*${ReadSid}:RX" }
    }
    & icacls.exe $Path @grants | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Could not configure read-only ACL on: $Path (icacls exit code $LASTEXITCODE)"
    }
}

function Set-SystemAdminOnlyAcl {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [switch]$IsDirectory
    )
    $grants = if ($IsDirectory) {
        @("/inheritance:r", "/grant", "*S-1-5-18:(OI)(CI)F", "/grant", "*S-1-5-32-544:(OI)(CI)F")
    } else {
        @("/inheritance:r", "/grant", "*S-1-5-18:F", "/grant", "*S-1-5-32-544:F")
    }
    & icacls.exe $Path @grants | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Could not configure SYSTEM/Admin-only ACL on: $Path (icacls exit code $LASTEXITCODE)"
    }
}

function Test-ProtectedSystemPath {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [switch]$WarnOnly
    )
    $allowedWriteSids = @(
        "S-1-5-18",
        "S-1-5-32-544",
        "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
    )
    $writeMask = (
        [System.Security.AccessControl.FileSystemRights]::WriteData -bor
        [System.Security.AccessControl.FileSystemRights]::AppendData -bor
        [System.Security.AccessControl.FileSystemRights]::WriteExtendedAttributes -bor
        [System.Security.AccessControl.FileSystemRights]::WriteAttributes -bor
        [System.Security.AccessControl.FileSystemRights]::CreateFiles -bor
        [System.Security.AccessControl.FileSystemRights]::CreateDirectories -bor
        [System.Security.AccessControl.FileSystemRights]::Delete -bor
        [System.Security.AccessControl.FileSystemRights]::DeleteSubdirectoriesAndFiles -bor
        [System.Security.AccessControl.FileSystemRights]::ChangePermissions -bor
        [System.Security.AccessControl.FileSystemRights]::TakeOwnership
    )
    $acl = Get-Acl -LiteralPath $Path
    $ownerSid = $null
    try {
        $ownerRef = $acl.GetOwner([System.Security.Principal.SecurityIdentifier])
        if ($ownerRef) {
            $ownerSid = $ownerRef.Value
        }
    } catch {
        $ownerSid = $acl.Owner
    }
    if (-not $ownerSid -or ($allowedWriteSids -notcontains $ownerSid)) {
        $msg = "Protected SYSTEM path '$Path' is owned by non-admin principal '$($acl.Owner)' ($ownerSid)."
        if ($WarnOnly) {
            Write-Warning $msg
            return $false
        }
        throw $msg
    }
    foreach ($rule in $acl.Access) {
        if ($rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow) {
            continue
        }
        if (($rule.FileSystemRights -band $writeMask) -eq 0) {
            continue
        }
        try {
            $sid = $rule.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value
        } catch {
            $sid = $rule.IdentityReference.Value
        }
        if ($allowedWriteSids -notcontains $sid) {
            $msg = "Protected SYSTEM path '$Path' grants write access ($($rule.FileSystemRights)) to non-admin principal '$($rule.IdentityReference.Value)' ($sid)."
            if ($WarnOnly) {
                Write-Warning $msg
                return $false
            }
            throw $msg
        }
    }
    return $true
}

function Sync-SystemSubtree {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$Destination,
        [string[]]$ExcludeDirs = @("__pycache__", ".pytest_cache")
    )
    if (-not (Test-Path -LiteralPath $Destination)) {
        New-Item -ItemType Directory -Force -Path $Destination | Out-Null
    }
    $args = @($Source, $Destination, "/MIR", "/NFL", "/NDL", "/NJH", "/NJS", "/NP")
    if ($ExcludeDirs.Count -gt 0) {
        $args += "/XD"
        $args += $ExcludeDirs
    }
    & robocopy.exe @args | Out-Null
    if ($LASTEXITCODE -ge 8) {
        throw "robocopy failed syncing '$Source' -> '$Destination' with exit code $LASTEXITCODE"
    }
}

$startup = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal `
    -UserId "SYSTEM" `
    -LogonType ServiceAccount `
    -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew `
    -RestartCount 10 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -Priority 1

$sourcePyvenvCfg = Join-Path $sourceVenvDir "pyvenv.cfg"
if (Test-Path -LiteralPath $sourcePyvenvCfg) {
    $homeLine = Get-Content -LiteralPath $sourcePyvenvCfg | Where-Object { $_ -match '^\s*home\s*=' } | Select-Object -First 1
    if ($homeLine) {
        $basePythonHome = ($homeLine -split '=', 2)[1].Trim()
        if ($basePythonHome -and (Test-Path -LiteralPath $basePythonHome)) {
            Test-ProtectedSystemPath -Path $basePythonHome -WarnOnly | Out-Null
        }
    }
}

foreach ($existingProtected in @($systemInstallDir, $programDataDir)) {
    if (Test-Path -LiteralPath $existingProtected) {
        Test-ProtectedSystemPath -Path $existingProtected | Out-Null
    }
}

foreach ($taskName in @(
    "PC Control System Agent",
    "PC Control Desktop Agent",
    "PC Control Hardware Sensors"
)) {
    if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    }
}
Start-Sleep -Seconds 2

if (-not (Test-Path -LiteralPath $systemInstallDir)) {
    New-Item -ItemType Directory -Force -Path $systemInstallDir | Out-Null
}
Set-ProtectedReadOnlyAcl -Path $systemInstallDir -IsDirectory

if (-not (Test-Path -LiteralPath $programDataDir)) {
    New-Item -ItemType Directory -Force -Path $programDataDir | Out-Null
}
# Sensor snapshots written by SYSTEM collector must be readable (not writable) by the desktop agent.
Set-ProtectedReadOnlyAcl -Path $programDataDir -IsDirectory -ReadSid $currentUserSid

foreach ($privateDir in @((Join-Path $systemInstallDir "data"), (Join-Path $systemInstallDir "logs"))) {
    if (-not (Test-Path -LiteralPath $privateDir)) {
        New-Item -ItemType Directory -Force -Path $privateDir | Out-Null
    }
    Set-SystemAdminOnlyAcl -Path $privateDir -IsDirectory
}
foreach ($secretName in @(".env", "config.json")) {
    $srcSecret = Join-Path $sourceDir $secretName
    $dstSecret = Join-Path $systemInstallDir $secretName
    if (Test-Path -LiteralPath $srcSecret) {
        if (-not (Test-Path -LiteralPath $dstSecret)) {
            New-Item -ItemType File -Path $dstSecret -Force | Out-Null
        }
        Set-SystemAdminOnlyAcl -Path $dstSecret
        [System.IO.File]::WriteAllBytes($dstSecret, [System.IO.File]::ReadAllBytes($srcSecret))
    }
}

Copy-Item -LiteralPath $sourceBootAgent -Destination $systemAgent -Force
$systemScriptsDir = Join-Path $systemInstallDir "scripts"
if (-not (Test-Path -LiteralPath $systemScriptsDir)) {
    New-Item -ItemType Directory -Force -Path $systemScriptsDir | Out-Null
}
Copy-Item -LiteralPath $sourceTypePassword -Destination (Join-Path $systemScriptsDir "type_password.py") -Force

Sync-SystemSubtree -Source (Join-Path $sourceDir "core") -Destination (Join-Path $systemInstallDir "core")
Sync-SystemSubtree -Source (Join-Path $sourceDir "system") -Destination (Join-Path $systemInstallDir "system")
Sync-SystemSubtree -Source $sourceHardwareDir -Destination $systemHardwareDir -ExcludeDirs @("esp8266", "__pycache__")
Sync-SystemSubtree -Source $sourceVenvDir -Destination (Join-Path $systemInstallDir ".venv")

Set-ProtectedReadOnlyAcl -Path $systemInstallDir -IsDirectory
foreach ($privateDir in @((Join-Path $systemInstallDir "data"), (Join-Path $systemInstallDir "logs"))) {
    Set-SystemAdminOnlyAcl -Path $privateDir -IsDirectory
}
foreach ($secretName in @(".env", "config.json")) {
    $dstSecret = Join-Path $systemInstallDir $secretName
    if (Test-Path -LiteralPath $dstSecret) {
        Set-SystemAdminOnlyAcl -Path $dstSecret
    }
}

foreach ($protectedPath in @($systemInstallDir, $systemPython, $systemAgent, $systemHardwareDir, $systemCollector, $programDataDir)) {
    Test-ProtectedSystemPath -Path $protectedPath | Out-Null
}

$pyvenvCfg = Join-Path $systemInstallDir ".venv\pyvenv.cfg"
if (Test-Path -LiteralPath $pyvenvCfg) {
    $homeLine = Get-Content -LiteralPath $pyvenvCfg | Where-Object { $_ -match '^\s*home\s*=' } | Select-Object -First 1
    if ($homeLine) {
        $basePythonHome = ($homeLine -split '=', 2)[1].Trim()
        if ($basePythonHome -and (Test-Path -LiteralPath $basePythonHome)) {
            Test-ProtectedSystemPath -Path $basePythonHome -WarnOnly | Out-Null
        }
    }
}

$agentAction = New-ScheduledTaskAction `
    -Execute $systemPython `
    -Argument ('"' + $systemAgent + '"') `
    -WorkingDirectory $systemInstallDir

Register-ScheduledTask `
    -TaskName "PC Control System Agent" `
    -Action $agentAction `
    -Trigger $startup `
    -Principal $principal `
    -Settings $settings `
    -Description "PC CONTROL MQTT core available before Windows logon" `
    -Force | Out-Null

$desktopTrigger = New-ScheduledTaskTrigger -AtLogOn -User $currentUser
$desktopPrincipal = New-ScheduledTaskPrincipal `
    -UserId $currentUser `
    -LogonType Interactive `
    -RunLevel Limited
$desktopAction = New-ScheduledTaskAction `
    -Execute $sourceDesktopPython `
    -Argument ('"' + $desktopAgent + '"') `
    -WorkingDirectory $sourceDir

Register-ScheduledTask `
    -TaskName "PC Control Desktop Agent" `
    -Action $desktopAction `
    -Trigger $desktopTrigger `
    -Principal $desktopPrincipal `
    -Settings $settings `
    -Description "PC CONTROL desktop control after user logon" `
    -Force | Out-Null

$sensorAction = New-ScheduledTaskAction `
    -Execute $systemCollector `
    -Argument ('"' + $snapshot + '"') `
    -WorkingDirectory $systemHardwareDir

Register-ScheduledTask `
    -TaskName "PC Control Hardware Sensors" `
    -Action $sensorAction `
    -Trigger $startup `
    -Principal $principal `
    -Settings $settings `
    -Description "Read-only PC CONTROL hardware sensors before logon" `
    -Force | Out-Null

Start-ScheduledTask -TaskName "PC Control Hardware Sensors"
Start-Sleep -Seconds 2
Start-ScheduledTask -TaskName "PC Control System Agent"
Start-ScheduledTask -TaskName "PC Control Desktop Agent"

$legacyShortcut = Join-Path ([Environment]::GetFolderPath("Startup")) "PC Control Agent.lnk"
if (Test-Path -LiteralPath $legacyShortcut) {
    Remove-Item -LiteralPath $legacyShortcut -Force
}

@(
    "installed=$(Get-Date -Format o)"
    "system_dir=$systemInstallDir"
    "desktop_dir=$sourceDir"
    "sensor_snapshot=$snapshot"
    "agent_task=PC Control System Agent"
    "desktop_task=PC Control Desktop Agent"
    "sensor_task=PC Control Hardware Sensors"
    "principal=SYSTEM"
    "trigger=AtStartup"
) | Set-Content -LiteralPath $logPath -Encoding UTF8
