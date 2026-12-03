# Register a Windows Task Scheduler job to keep `t3ctl inbox` running at logon.
# Run in PowerShell from the repo root (or pass explicit paths):
#   powershell -ExecutionPolicy Bypass -File .\deploy\windows\register-inbox-task.ps1

param(
    [string]$TaskName = "T3OrchestratorInbox",
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 3774,
    [string]$T3WebUrl = "",
    [string]$Token = ""
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$CliEntry = Join-Path $RepoRoot "bin\t3ctl"
$PythonExe = (Get-Command python -ErrorAction Stop).Source

$ArgList = "`"$CliEntry`" inbox --host $BindHost --port $Port"
if ($T3WebUrl) {
    $ArgList += " --t3-url `"$T3WebUrl`""
}
if ($Token) {
    $ArgList += " --token `"$Token`""
}

$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument $ArgList -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -AtLogOn
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
Write-Host "Registered scheduled task '$TaskName' -> $PythonExe $ArgList"
Write-Host "Start immediately with: Start-ScheduledTask -TaskName $TaskName"
