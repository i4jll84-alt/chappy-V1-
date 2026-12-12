$ErrorActionPreference = 'Stop'
$project = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$start = [datetime]::new(2026, 12, 14, 8, 45, 0)
if ([TimeZoneInfo]::Local.Id -ne 'Tokyo Standard Time') {
    throw 'The Plan E task requires the Windows system time zone to be Tokyo.'
}
$python = Join-Path $project '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'V1 Python was not found.' }
$name = 'JPX-PlanE-MUFG-Paper'
$action = New-ScheduledTaskAction -Execute $python -Argument '-B -X utf8 -m trading_system.research.plan_e_sor_capture' -WorkingDirectory $project
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $start
$trigger.StartBoundary = $start.ToString("yyyy-MM-ddTHH:mm:ss")
$identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
$options = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 8)
Register-ScheduledTask -TaskName $name -TaskPath '\' -Action $action -Trigger $trigger -Principal $principal -Settings $options -Description 'Three Plan E SOR paper accounts: broker eligibility and Tokyo quotes, local fills.' -Force | Select-Object TaskName,State
Get-ScheduledTaskInfo -TaskName $name -TaskPath '\' | Select-Object NextRunTime
