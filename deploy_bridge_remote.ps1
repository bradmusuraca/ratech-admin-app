$h = @{ apikey = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6Im9wZ3ZhcGNsZnRkbWRvbXFjZ3ZsIiwicm9sZSI6InNlcnZpY2Vfcm9sZSIsImlhdCI6MTc5MjAxMTA2MSwiZXhwIjoyMTA3NTg3MDYxfQ.IqFHURznmis6DGHlim6LLXYaMNxPWeSs91RK_Lyq_Ss'; Authorization = 'Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6Im9wZ3ZhcGNsZnRkbWRvbXFjZ3ZsIiwicm9sZSI6InNlcnZpY2Vfcm9sZSIsImlhdCI6MTc5MjAxMTA2MSwiZXhwIjoyMTA3NTg3MDYxfQ.IqFHURznmis6DGHlim6LLXYaMNxPWeSs91RK_Lyq_Ss' }
$row = Invoke-RestMethod -Uri 'https://opgvapclftdmdomqcgvl.supabase.co/rest/v1/bridge_deploy?id=eq.1&select=b64' -Headers $h -TimeoutSec 60
$bytes = [Convert]::FromBase64String($row[0].b64)
[IO.File]::WriteAllBytes('C:\sage_bridge\bridge.ps1', $bytes)
Copy-Item C:\sage_bridge\bridge.ps1 C:\sage_bridge\sage_bridge_run.ps1 -Force
$fh = (Get-FileHash C:\sage_bridge\bridge.ps1 -Algorithm SHA256).Hash
Write-Host ('written ' + $bytes.Length + ' bytes; sha256 match: ' + ($fh -eq 'F1D1100787BA57FC534DC988D7B8922B932B97C87CC2C5D254E60B6896671044'))
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'sage_bridge_run\.ps1' } | ForEach-Object {
    Write-Host ('stopping bridge pid ' + $_.ProcessId); Stop-Process -Id $_.ProcessId -Force
}
Start-Sleep 2
Start-ScheduledTask -TaskName 'RatechBridge'
Start-Sleep 4
$p = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'sage_bridge_run\.ps1' }
if ($p) { $p | ForEach-Object { Write-Host ('bridge restarted pid ' + $_.ProcessId) } } else { Write-Host 'WARN: no bridge process after restart' }
