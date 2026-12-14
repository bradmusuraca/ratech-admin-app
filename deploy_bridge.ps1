# Deploy the repo's sage_bridge/bridge.ps1 to the Sage PC.
# Transport: base64 goes into a scratch Supabase table (process-arg limits
# kill big inline commands); the remote command downloads it via REST,
# verifies SHA256, writes bridge.ps1 + sage_bridge_run.ps1, restarts bridge.
$ErrorActionPreference = 'Stop'

$sup = @{}
Get-Content "$PSScriptRoot\sage_bridge\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $sup[$k.Trim()] = $v.Trim() }
$key = $sup['SUPABASE_KEY']
$sbase = $sup['SUPABASE_URL'].TrimEnd('/') + '/rest/v1'

$bytes = [IO.File]::ReadAllBytes("$PSScriptRoot\sage_bridge\bridge.ps1")
$b64 = [Convert]::ToBase64String($bytes)
$hash = (Get-FileHash "$PSScriptRoot\sage_bridge\bridge.ps1" -Algorithm SHA256).Hash
Write-Host "local bridge.ps1 sha256: $hash ($($bytes.Length) bytes, b64 $($b64.Length) chars)"

# 1. scratch table
$ddl = '{"query":"create table if not exists bridge_deploy (id int primary key, b64 text)"}'
$ddl | Out-File -Encoding ascii "$PSScriptRoot\deploy_ddl.json"
& curl.exe -s -X POST "$sbase/rpc/exec_sql" -H "apikey: $key" -H "Authorization: Bearer $key" -H "Content-Type: application/json" -d "@$PSScriptRoot\deploy_ddl.json"
Write-Host ""

# 2. stage payload (base64 has no single quotes - safe in a SQL literal)
$sql = "insert into bridge_deploy (id, b64) values (1, '$b64') on conflict (id) do update set b64 = excluded.b64"
@{ query = $sql } | ConvertTo-Json -Compress | Out-File -Encoding ascii "$PSScriptRoot\deploy_stage.json"
$resp = & curl.exe -s -X POST "$sbase/rpc/exec_sql" -H "apikey: $key" -H "Authorization: Bearer $key" -H "Content-Type: application/json" -d "@$PSScriptRoot\deploy_stage.json"
Write-Host "stage response: $resp"

# 3. small remote command: download, verify, write, restart
# NOTE: no double quotes anywhere in the remote command - the poller spawns
# powershell.exe with the command as a process argument, and the Win32
# command-line parser strips embedded double quotes before PowerShell sees
# them. Single quotes are opaque to that layer and survive intact.
$remote = @"
`$h = @{ apikey = '$key'; Authorization = 'Bearer $key' }
`$row = Invoke-RestMethod -Uri '$($sup['SUPABASE_URL'].TrimEnd('/'))/rest/v1/bridge_deploy?id=eq.1&select=b64' -Headers `$h -TimeoutSec 60
`$bytes = [Convert]::FromBase64String(`$row[0].b64)
[IO.File]::WriteAllBytes('C:\sage_bridge\bridge.ps1', `$bytes)
Copy-Item C:\sage_bridge\bridge.ps1 C:\sage_bridge\sage_bridge_run.ps1 -Force
`$fh = (Get-FileHash C:\sage_bridge\bridge.ps1 -Algorithm SHA256).Hash
Write-Host ('written ' + `$bytes.Length + ' bytes; sha256 match: ' + (`$fh -eq '$hash'))
Get-CimInstance Win32_Process | Where-Object { `$_.CommandLine -match 'sage_bridge_run\.ps1' } | ForEach-Object {
    Write-Host ('stopping bridge pid ' + `$_.ProcessId); Stop-Process -Id `$_.ProcessId -Force
}
Start-Sleep 2
Start-ScheduledTask -TaskName 'RatechBridge'
Start-Sleep 4
`$p = Get-CimInstance Win32_Process | Where-Object { `$_.CommandLine -match 'sage_bridge_run\.ps1' }
if (`$p) { `$p | ForEach-Object { Write-Host ('bridge restarted pid ' + `$_.ProcessId) } } else { Write-Host 'WARN: no bridge process after restart' }
"@
$remote | Out-File -Encoding ascii "$PSScriptRoot\deploy_bridge_remote.ps1"
Write-Host "remote command ready ($($remote.Length) chars)"
