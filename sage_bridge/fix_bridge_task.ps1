# fix_bridge_task.ps1 - run ELEVATED on JOHN-PC.
# The RatechBridge task runs with RunLevel=Highest (elevated). Elevated
# processes don't share John's SMB session to \\RATECHSVR, so the Sage API
# can't resolve the company datapath -> RequestAccess throws
# "SetDefaultDatabase". Switching the task to Limited puts the bridge in
# the same context where the UNC/diag calls succeed.
$ErrorActionPreference = 'Continue'

$pids = (Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'sage_bridge_run\.ps1' }).ProcessId
if ($pids) { Stop-Process -Id $pids -Force; "killed old bridge pid(s): $($pids -join ', ')" }

Set-ScheduledTask -TaskName RatechBridge -Principal (New-ScheduledTaskPrincipal -UserId John -LogonType Interactive -RunLevel Limited)
"RunLevel now: " + (Get-ScheduledTask RatechBridge).Principal.RunLevel

Start-ScheduledTask -TaskName RatechBridge
"task started - check C:\sage_bridge\bridge_out.log for 'sage open OK'"
