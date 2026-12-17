# Generic: stage a local .ps1 via bridge_deploy and execute it on the Sage PC.
# Usage: powershell -ExecutionPolicy Bypass -File run_remote_script.ps1 -ScriptPath .\cust_probe.ps1 [-RunId 2]
param([string]$ScriptPath, [int]$RunId = 7)
$ErrorActionPreference = 'Stop'
$sup = @{}
Get-Content "$PSScriptRoot\sage_bridge\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $sup[$k.Trim()] = $v.Trim() }
$key = $sup['SUPABASE_KEY']
$sbase = $sup['SUPABASE_URL'].TrimEnd('/') + '/rest/v1'
$bytes = [IO.File]::ReadAllBytes($ScriptPath)
$b64 = [Convert]::ToBase64String($bytes)
$sql = "insert into bridge_deploy (id, b64) values ($RunId, '$b64') on conflict (id) do update set b64 = excluded.b64"
@{ query = $sql } | ConvertTo-Json -Compress | Out-File -Encoding ascii "$PSScriptRoot\stage_tmp.json"
$resp = & curl.exe -s -X POST "$sbase/rpc/exec_sql" -H "apikey: $key" -H "Authorization: Bearer $key" -H "Content-Type: application/json" -d "@$PSScriptRoot\stage_tmp.json"
Write-Host "stage: $resp"
$remote = @"
`$h = @{ apikey = '$key'; Authorization = 'Bearer $key' }
`$row = Invoke-RestMethod -Uri '$($sup['SUPABASE_URL'].TrimEnd('/'))/rest/v1/bridge_deploy?id=eq.$RunId&select=b64' -Headers `$h -TimeoutSec 60
[IO.File]::WriteAllBytes('C:\sage_bridge\runme.ps1', [Convert]::FromBase64String(`$row[0].b64))
powershell -ExecutionPolicy Bypass -File C:\sage_bridge\runme.ps1
Write-Host 'script executed'
"@
$remote | Out-File -Encoding ascii "$PSScriptRoot\remote_tmp.ps1"
Write-Host ($remote -join "`n")
Write-Host '---'
powershell -ExecutionPolicy Bypass -File sage_run.ps1 -Command $remote
