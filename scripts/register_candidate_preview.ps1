param([switch]$Preview)
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$python = Join-Path $project '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Project Python missing' }
if ((Get-TimeZone).Id -ne 'Tokyo Standard Time') { throw 'Japan time required' }
$name = 'JPX-NextSession-Candidates'
$arguments = '-B -X utf8 -m trading_system.candidate_preview'
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $project
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 12)
$days = @('Monday','Tuesday','Wednesday','Thursday','Friday')
$times = @('08:16','08:19','08:25','08:31','08:56','09:05','18:45','19:10','22:00','22:15','23:45')
$triggers = @(
    foreach ($t in $times) { New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At $t }
    New-ScheduledTaskTrigger -AtLogOn -User $user
)
$task = New-ScheduledTask -Action $action -Principal $principal -Settings $settings -Trigger $triggers -Description 'Read local evening paper candidates and morning decisions. No orders, account writes or network.'
$existing = Get-ScheduledTask -TaskPath '\' | Where-Object TaskName -eq $name
if ($existing -and (-not $existing.Settings.Enabled -or @($existing.Actions).Count -ne 1 -or
    $existing.Actions.WorkingDirectory -ne $project -or $existing.Actions.Execute -ne $python -or
    $existing.Actions.Arguments -ne $arguments -or $existing.State -ne 'Ready')) {
    throw 'Disabled, busy or conflicting task'
}
if ($Preview) {
    [pscustomobject]@{Name=$name;Times=$times;Logon=$true;Action=$arguments;Existing=[bool]$existing} | ConvertTo-Json
    return
}
Register-ScheduledTask -TaskName $name -TaskPath '\' -InputObject $task -Force | Select-Object TaskName,State
