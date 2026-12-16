$ErrorActionPreference = 'Stop'
$sup = @{}
Get-Content "$PSScriptRoot\sage_bridge\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $sup[$k.Trim()] = $v.Trim() }
$key = $sup['SUPABASE_KEY']
$url = $sup['SUPABASE_URL'].TrimEnd('/')
$hash = (Get-FileHash "$PSScriptRoot\sage_bridge\bridge.ps1" -Algorithm SHA256).Hash
$remote = @"
`$h = @{ apikey = '$key'; Authorization = 'Bearer $key' }
`$rows = Invoke-RestMethod -Uri '$url/rest/v1/bridge_deploy?select=id,b64' -Headers `$h -TimeoutSec 60
`$b1 = (`$rows | Where-Object { `$_.id -eq 1 }).b64
`$b3 = (`$rows | Where-Object { `$_.id -eq 3 }).b64
[IO.File]::WriteAllBytes('C:\sage_bridge\bridge.ps1', [Convert]::FromBase64String(`$b1))
Copy-Item C:\sage_bridge\bridge.ps1 C:\sage_bridge\sage_bridge_run.ps1 -Force
[IO.File]::WriteAllBytes('C:\sage_bridge\start_bridge.ps1', [Convert]::FromBase64String(`$b3))
`$fh = (Get-FileHash C:\sage_bridge\bridge.ps1 -Algorithm SHA256).Hash
Write-Host ('bridge sha match: ' + (`$fh -eq '$hash'))
Get-CimInstance Win32_Process | Where-Object { `$_.ProcessId -ne `$PID -and `$_.CommandLine -notmatch 'start_bridge' -and (`$_.CommandLine -match 'sage_bridge_run\.ps1' -or `$_.CommandLine -match 'sage_bridge\\bridge\.ps1') } | ForEach-Object {
    Write-Host ('stopping pid ' + `$_.ProcessId); Stop-Process -Id `$_.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep 2
Start-ScheduledTask -TaskName 'RatechBridge'
Start-Sleep 4
`$p = Get-CimInstance Win32_Process | Where-Object { `$_.CommandLine -match 'sage_bridge_run' }
Write-Host ('instances now: ' + @(`$p).Count)
"@
$remote | Out-File -Encoding ascii "$PSScriptRoot\deploy_all_remote.txt"
Write-Host "remote ready ($($remote.Length) chars)"
