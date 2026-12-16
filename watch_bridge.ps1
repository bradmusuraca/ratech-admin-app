$out = 'C:\sage_bridge\watch_out.txt'
if (Test-Path $out) { Remove-Item $out -Force }
$end = (Get-Date).AddMinutes(3)
while ((Get-Date) -lt $end) {
    $ts = Get-Date -Format 'HH:mm:ss'
    $procs = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'sage_bridge_run' } | ForEach-Object { "$($_.ProcessId)@$($_.CreationDate.ToString('HH:mm:ss'))" }
    $pstr = if ($procs) { $procs -join ',' } else { 'NONE' }
    $probe = if (Test-Path 'C:\sage_bridge\sync_probe.log') { (Get-Item 'C:\sage_bridge\sync_probe.log').Length } else { 'no' }
    $lastLog = (Get-Content 'C:\sage_bridge\bridge_out.log' -Tail 1)
    Add-Content $out "$ts procs=[$pstr] probe=$probe last=[$lastLog]"
    Start-Sleep 5
}
