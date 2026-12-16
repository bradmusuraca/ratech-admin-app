$ErrorActionPreference = 'Stop'
$sup = @{}
Get-Content "$PSScriptRoot\sage_bridge\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $sup[$k.Trim()] = $v.Trim() }
$key = $sup['SUPABASE_KEY']
$url = $sup['SUPABASE_URL'].TrimEnd('/')
$remote = @"
`$h = @{ apikey = '$key'; Authorization = 'Bearer $key' }
`$row = Invoke-RestMethod -Uri '$url/rest/v1/bridge_deploy?id=eq.2&select=b64' -Headers `$h -TimeoutSec 30
[IO.File]::WriteAllBytes('C:\sage_bridge\watch_bridge.ps1', [Convert]::FromBase64String(`$row[0].b64))
Start-Process powershell.exe -ArgumentList '-ExecutionPolicy Bypass -File C:\sage_bridge\watch_bridge.ps1' -WindowStyle Hidden
Write-Host 'watcher launched'
"@
$remote | Out-File -Encoding ascii "$PSScriptRoot\watch_remote_cmd.txt"
Write-Host "remote cmd ready"
