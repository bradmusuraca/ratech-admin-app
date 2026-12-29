# start_bridge.ps1 - watchdog launcher for the Sage bridge.
# Scheduled every few minutes: if no bridge instance is running, start one
# hidden in the background. Exits instantly when the bridge is already up.
#
# To see live bridge output instead, run sage_bridge_run.ps1 manually in a
# visible PowerShell window (the watchdog leaves it alone).

# Aliveness = the GLOBAL mutex, not a process-name match. This script runs
# from a Password-logon task (session 0): it cannot see interactive-session
# processes' command lines, and a session-0 bridge is invisible to them back.
# Worse, a session-0 bridge cannot drive the Sage GUI for AutoIt imports.
# The mutex is the only check that sees across sessions.
$m = New-Object System.Threading.Mutex($false, 'Global\RatechSageBridgeSingleInstance')
try { $free = $m.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $free = $true }
if ($free) { try { $m.ReleaseMutex() } catch { } }
$m.Dispose()
if (-not $free) { exit 0 }

# Prefer the interactive session: only a bridge in John's logged-on session
# can drive the Sage GUI (AutoIt journal imports). If nobody is logged on,
# fall back to spawning here - API work still runs; GUI imports wait for a
# real session.
Start-ScheduledTask -TaskName 'RATECHBRIDGE' -ErrorAction SilentlyContinue
Start-Sleep -Seconds 20
$m2 = New-Object System.Threading.Mutex($false, 'Global\RatechSageBridgeSingleInstance')
try { $free2 = $m2.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $free2 = $true }
if ($free2) { try { $m2.ReleaseMutex() } catch { } }
$m2.Dispose()
if (-not $free2) { exit 0 }

$bridge = Join-Path $PSScriptRoot 'sage_bridge_run.ps1'
if (-not (Test-Path $bridge)) { $bridge = Join-Path $PSScriptRoot 'bridge.ps1' }
$log    = Join-Path $PSScriptRoot 'bridge_out.log'
# 32-bit PowerShell - the Sage managed API won't load in a 64-bit process.
# All output streams append to bridge_out.log since no window exists.
Start-Process "C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe" `
    -ArgumentList "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command `"& '$bridge' *>> '$log'`"" `
    -WorkingDirectory $PSScriptRoot
