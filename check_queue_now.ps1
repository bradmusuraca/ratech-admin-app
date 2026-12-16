$ErrorActionPreference = 'Stop'
$sup = @{}
Get-Content "$PSScriptRoot\sage_bridge\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $sup[$k.Trim()] = $v.Trim() }
$key = $sup['SUPABASE_KEY']
$url = $sup['SUPABASE_URL'].TrimEnd('/')
$h = @{ apikey = $key; Authorization = "Bearer $key" }
$rows = Invoke-RestMethod -Uri "$url/rest/v1/sage_order_queue?status=in.(pending,processing)&select=order_key,job_type,status,updated_at&order=updated_at.desc&limit=10" -Headers $h -TimeoutSec 30
Write-Host ("pending/processing rows: " + @($rows).Count)
foreach ($r in $rows) { Write-Host ("  $($r.job_type) [$($r.status)] $($r.order_key.Substring(0,12)) upd $($r.updated_at)") }
