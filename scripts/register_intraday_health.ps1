param([switch]$Preview,[switch]$MonitorOnly)
$ErrorActionPreference = 'Stop'
$healthProject = Split-Path -Parent $PSScriptRoot
$healthPython = Join-Path $healthProject '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $healthPython -PathType Leaf)) { throw 'Project Python missing' }
if ((Get-TimeZone).Id -ne 'Tokyo Standard Time') { throw 'Asia/Tokyo required' }
$healthUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$healthPrincipal = New-ScheduledTaskPrincipal -UserId $healthUser -LogonType Interactive -RunLevel Limited
$healthDays = @('Monday','Tuesday','Wednesday','Thursday','Friday')
$healthTriggers = @(
    foreach ($healthAt in @('07:30','07:35','07:45','08:00','08:15','08:20','08:25','08:30','08:35','08:40','08:45','08:50','08:55','09:05','12:35','15:28')) {
        $weekly = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $healthDays -At $healthAt
        if ($healthAt -in '09:05','12:35') {
            $minutes = if ($healthAt -eq '09:05') { 141 } else { 171 }
            $pattern = New-ScheduledTaskTrigger -Once -At $healthAt -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Minutes $minutes)
            $weekly.Repetition = $pattern.Repetition
        }
        $weekly
    }
    New-ScheduledTaskTrigger -AtLogOn -User $healthUser
)
$healthSpecs = @(
    @{Name='JPX-IntradayHealth';Arguments='-B -X utf8 -m trading_system.intraday_health';Main=$true},
    @{Name='JPX-IntradayHealth-Desktop';Arguments='-B -X utf8 -m trading_system.intraday_health_worker --broker gui';Main=$false},
    @{Name='JPX-IntradayHealth-Kabu';Arguments='-B -X utf8 -m trading_system.intraday_health_worker --broker kabu_recovery';Main=$false},
    @{Name='JPX-IntradayHealth-Rakuten';Arguments='-B -X utf8 -m trading_system.intraday_health_worker --broker panel';Main=$false}
)
$healthTasks = @()
foreach ($healthSpec in $healthSpecs) {
    if ($MonitorOnly -and -not $healthSpec.Main) { continue }
    $healthAction = New-ScheduledTaskAction -Execute $healthPython -Argument $healthSpec.Arguments -WorkingDirectory $healthProject
    $healthLimit = if ($healthSpec.Main) { New-TimeSpan -Minutes 5 } else { [TimeSpan]::Zero }
    $healthSettings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit $healthLimit -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $healthParams = @{
        Action=$healthAction;Principal=$healthPrincipal;Settings=$healthSettings
        Description='Local intraday checks: 07:30-08:55 preflight; every five minutes during market sessions, final check 15:28 JST. No Codex dependency, no live orders. Exchange calendar and manual stops respected.'
    }
    if ($healthSpec.Main) { $healthParams.Trigger = $healthTriggers }
    $healthTask = New-ScheduledTask @healthParams
    $healthTasks += @{Name=$healthSpec.Name;Task=$healthTask}
    $healthExisting = Get-ScheduledTask -TaskPath '\' | Where-Object TaskName -eq $healthSpec.Name
    if ($healthExisting -and -not $healthExisting.Settings.Enabled) { throw ("Task is disabled: " + $healthSpec.Name) }
    if ($healthExisting -and (
        $healthExisting.Actions.Execute -ne $healthPython -or
        $healthExisting.Actions.Arguments -ne $healthSpec.Arguments -or
        $healthExisting.Actions.WorkingDirectory -ne $healthProject
    )) { throw ('Task name conflict: ' + $healthSpec.Name) }
}
if ($Preview) {
    $healthTasks | ForEach-Object {
        [pscustomobject]@{
            Name=$_.Name;Execute=$_.Task.Actions.Execute;Arguments=$_.Task.Actions.Arguments
            WorkingDirectory=$_.Task.Actions.WorkingDirectory
            Triggers=@($_.Task.Triggers | ForEach-Object { @{Start=$_.StartBoundary;Type=$_.CimClass.CimClassName;Interval=$_.Repetition.Interval;Duration=$_.Repetition.Duration} })
            LogonType=$_.Task.Principal.LogonType.ToString()
            MultipleInstances=$_.Task.Settings.MultipleInstances.ToString()
            ExecutionTimeLimit=$_.Task.Settings.ExecutionTimeLimit
        }
    } | ConvertTo-Json -Depth 6
    exit 0
}
foreach ($healthEntry in $healthTasks) {
    Register-ScheduledTask -TaskName $healthEntry.Name -TaskPath '\' -InputObject $healthEntry.Task -Force | Select-Object TaskName,State
}
