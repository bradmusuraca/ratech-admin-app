# Stage cleanup_test.ps1 into bridge_deploy and run it on the Sage PC.
$ErrorActionPreference = 'Stop'
$sup = @{}
Get-Content "$PSScriptRoot\sage_bridge\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $sup[$k.Trim()] = $v.Trim() }
$key = $sup['SUPABASE_KEY']
$sbase = $sup['SUPABASE_URL'].TrimEnd('/') + '/rest/v1'

$bytes = [IO.File]::ReadAllBytes("$PSScriptRoot\cleanup_test.ps1")
$b64 = [Convert]::ToBase64String($bytes)
$sql = "insert into bridge_deploy (id, b64) values (12, '$b64') on conflict (id) do update set b64 = excluded.b64"
@{ query = $sql } | ConvertTo-Json -Compress | Out-File -Encoding ascii "$PSScriptRoot\stage_probe.json"
$resp = & curl.exe -s -X POST "$sbase/rpc/exec_sql" -H "apikey: $key" -H "Authorization: Bearer $key" -H "Content-Type: application/json" -d "@$PSScriptRoot\stage_probe.json"
Write-Host "stage: $resp"

$remote = @"
`$h = @{ apikey = '$key'; Authorization = 'Bearer $key' }
`$row = Invoke-RestMethod -Uri '$($sup['SUPABASE_URL'].TrimEnd('/'))/rest/v1/bridge_deploy?id=eq.12&select=b64' -Headers `$h -TimeoutSec 60
[IO.File]::WriteAllBytes('C:\sage_bridge\cleanup_test.ps1', [Convert]::FromBase64String(`$row[0].b64))
& powershell -NoProfile -ExecutionPolicy Bypass -File C:\sage_bridge\cleanup_test.ps1
Start-Sleep 2
Get-Content C:\sage_bridge\cleanup_test.txt -ErrorAction SilentlyContinue
"@
& "$PSScriptRoot\sage_run.ps1" -Command $remote -TimeoutSeconds 280
Write-Host "`n--- retry fetch in case of timeout ---"
