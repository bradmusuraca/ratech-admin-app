# start_bridge.ps1 - watchdog launcher for the Sage bridge.
# Scheduled every few minutes: if no bridge instance is running, start one
# hidden in the background. Exits instantly when the bridge is already up.
#
# To see live bridge output instead, run sage_bridge_run.ps1 manually in a
# visible PowerShell window (the watchdog leaves it alone).

# The bridge runs as sage_bridge_run.ps1 (AV-renamed copy of bridge.ps1).
# Checking only '\bridge.ps1' misses it - historically that made the
# watchdog spawn a SECOND concurrent bridge, and the pair corrupted each
# other's Sage COM sessions. The bridge also carries a named mutex as a
# hard single-instance guarantee, but don't rely on it alone.
$running = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
           Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match 'sage_bridge_run\.ps1|\bridge\.ps1' -and $_.CommandLine -notmatch 'start_bridge' }
if ($running) { exit 0 }

$bridge = Join-Path $PSScriptRoot 'sage_bridge_run.ps1'
if (-not (Test-Path $bridge)) { $bridge = Join-Path $PSScriptRoot 'bridge.ps1' }
$log    = Join-Path $PSScriptRoot 'bridge_out.log'
# 32-bit PowerShell - the Sage managed API won't load in a 64-bit process.
# All output streams append to bridge_out.log since no window exists.
Start-Process "C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe" `
    -ArgumentList "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command `"& '$bridge' *>> '$log'`"" `
    -WorkingDirectory $PSScriptRoot
