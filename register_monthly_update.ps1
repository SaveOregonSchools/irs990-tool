[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Python,
    [Parameter(Mandatory)][string]$Runner,
    [Parameter(Mandatory)][string]$Config,
    [switch]$TestAction,
    [switch]$Interactive
)
$ErrorActionPreference = 'Stop'
$taskName = 'IRS990 Monthly Staging Update'
$description = 'IRS990 monthly source checks, private staging and release verification.'
$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing -and $existing.Description -ne $description) {
    throw "A different task already uses the requested name."
}
if ($existing -and $existing.State -eq 'Running') {
    throw "The monthly updater is already running."
}
$exe = (Resolve-Path -LiteralPath $Python).ProviderPath
$scriptFile = (Resolve-Path -LiteralPath $Runner).ProviderPath
$configFile = (Resolve-Path -LiteralPath $Config).ProviderPath
if ([IO.Path]::GetFileName($scriptFile) -ne 'monthly_update.py') { throw 'Select monthly_update.py.' }
if ((Get-TimeZone).Id -ne 'Pacific Standard Time') { throw 'This schedule uses the Pacific Windows time zone.' }
$nowLocal = Get-Date
$first = Get-Date -Year $nowLocal.Year -Month $nowLocal.Month -Day 23 -Hour 4 -Minute 0 -Second 0
if ($nowLocal -ge $first) { $first = $first.AddMonths(1) }
$first = $first.ToString('yyyy-MM-ddTHH:mm:ss')
$identity = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$arguments = '-B -u "' + $scriptFile + '" --config "' + $configFile + '"'
if ($TestAction) { $arguments += ' --self-test' }
$logon = if ($Interactive) { 'InteractiveToken' } else { 'S4U' }
$exeXml = [Security.SecurityElement]::Escape($exe)
$argsXml = [Security.SecurityElement]::Escape($arguments)
$folder = [Security.SecurityElement]::Escape([IO.Path]::GetDirectoryName($scriptFile))
$xml = @"
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>$description</Description></RegistrationInfo>
  <Triggers><CalendarTrigger><StartBoundary>$first</StartBoundary><Enabled>true</Enabled><ScheduleByMonth>
    <DaysOfMonth><Day>23</Day></DaysOfMonth><Months><January/><February/><March/><April/><May/><June/>
    <July/><August/><September/><October/><November/><December/></Months>
  </ScheduleByMonth></CalendarTrigger></Triggers>
  <Principals><Principal id="Updater"><UserId>$identity</UserId><LogonType>$logon</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit></Settings>
  <Actions Context="Updater"><Exec><Command>$exeXml</Command><Arguments>$argsXml</Arguments><WorkingDirectory>$folder</WorkingDirectory></Exec></Actions>
</Task>
"@
Register-ScheduledTask -TaskName $taskName -Xml $xml -Force -ErrorAction Stop | Out-Null
$task = Get-ScheduledTask -TaskName $taskName
[xml]$registered = Export-ScheduledTask -TaskName $taskName
$calendar = $registered.Task.Triggers.CalendarTrigger
if ($registered.Task.Triggers.ChildNodes.Count -ne 1 -or $calendar.ScheduleByMonth.DaysOfMonth.Day -ne 23 -or
    $calendar.ScheduleByMonth.Months.ChildNodes.Count -ne 12 -or $task.Actions[0].Arguments -ne $arguments -or
    $registered.Task.Settings.MultipleInstancesPolicy -ne 'IgnoreNew' -or $registered.Task.Settings.StartWhenAvailable -ne 'true') {
    throw 'The registered task definition differs from the requested monthly schedule.'
}
[pscustomobject]@{Name=$taskName; NextRun=(Get-ScheduledTaskInfo -TaskName $taskName).NextRunTime.ToString('o');
   AccountType=$logon; TestAction=[bool]$TestAction; StartWhenAvailable=$true; TriggerCount=1; Day=23}
