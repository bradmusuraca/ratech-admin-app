$ErrorActionPreference = 'Stop'
$sup = @{}
Get-Content "$PSScriptRoot\sage_bridge\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $sup[$k.Trim()] = $v.Trim() }
$key = $sup['SUPABASE_KEY']
$url = $sup['SUPABASE_URL'].TrimEnd('/')
$h = @{ apikey = $key; Authorization = "Bearer $key" }
$rows = Invoke-RestMethod -Uri "$url/rest/v1/open_orders?status=in.(open,short,partial)&sage_order_no=not.is.null&select=order_key,sage_order_no,lines,status" -Headers $h -TimeoutSec 30
foreach ($r in $rows) {
    Write-Host "SO $($r.sage_order_no) [$($r.status)]:"
    foreach ($l in $r.lines) {
        $qs = if ($null -ne $l.qty_shipped) { $l.qty_shipped } else { 'MISSING' }
        Write-Host "  $($l.item_id): req=$($l.qty_required) shipped=$qs packed=$($l.qty_packed)"
    }
}
