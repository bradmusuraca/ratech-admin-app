$ErrorActionPreference = 'Stop'
$sup = @{}
Get-Content "$PSScriptRoot\sage_bridge\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $sup[$k.Trim()] = $v.Trim() }
$key = $sup['SUPABASE_KEY']
$sbase = $sup['SUPABASE_URL'].TrimEnd('/') + '/rest/v1'
$b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes("$PSScriptRoot\watch_bridge.ps1"))
$sql = "insert into bridge_deploy (id, b64) values (2, '$b64') on conflict (id) do update set b64 = excluded.b64"
@{ query = $sql } | ConvertTo-Json -Compress | Out-File -Encoding ascii "$PSScriptRoot\stage_w.json"
$resp = & curl.exe -s -X POST "$sbase/rpc/exec_sql" -H "apikey: $key" -H "Authorization: Bearer $key" -H "Content-Type: application/json" -d "@$PSScriptRoot\stage_w.json"
Write-Host "stage: $resp"
