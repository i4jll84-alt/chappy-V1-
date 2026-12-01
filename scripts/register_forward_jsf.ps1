param([switch]$Preview)
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$python = Join-Path $project '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Project pythonw missing' }
if ((Get-TimeZone).Id -ne 'Tokyo Standard Time') { throw 'This schedule requires Asia/Tokyo' }
$config = (Get-Content -LiteralPath (Join-Path $project 'config/forward-plans.json') -Raw -Encoding UTF8 | ConvertFrom-Json).jsf_morning
$times = @($config.fetch_times) + @($config.receipt_cutoff,'09:05')
$name = 'JPX-ForwardPaper-JSF'
$arguments = '-B -X utf8 -m trading_system.plan_jsf_schedule'
$existing = Get-ScheduledTask -TaskPath '\' | Where-Object TaskName -eq $name
if ($existing -and ($existing.Actions.Execute -ne $python -or $existing.Actions.Arguments -ne $arguments -or $existing.Actions.WorkingDirectory -ne $project)) { throw 'Task name already in use' }
if ($Preview) { $times; return }
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $project
$triggers = foreach ($slot in $times) {
    New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $slot
}
$options = New-ScheduledTaskSettingsSet -MultipleInstances Queue -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Minutes 20)
Register-ScheduledTask -TaskName $name -TaskPath '\' -Action $action -Trigger $triggers -Settings $options -Principal $principal -Force | Select-Object TaskName,State
