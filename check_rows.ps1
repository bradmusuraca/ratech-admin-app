$ErrorActionPreference = 'Stop'
$sup = @{}
Get-Content "$PSScriptRoot\sage_bridge\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $sup[$k.Trim()] = $v.Trim() }
$key = $sup['SUPABASE_KEY']
$url = $sup['SUPABASE_URL'].TrimEnd('/')
$h = @{ apikey = $key; Authorization = "Bearer $key" }
$rows = Invoke-RestMethod -Uri "$url/rest/v1/open_orders?sage_order_no=in.(57424,57425,57426)&select=order_key,sage_order_no,status,updated_at&order=updated_at.desc" -Headers $h -TimeoutSec 30
foreach ($r in $rows) { Write-Host ("SO $($r.sage_order_no) [$($r.status)] updated $($r.updated_at)") }
