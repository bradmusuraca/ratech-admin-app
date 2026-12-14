# Stage 1 - DRY RUN: analyze the Dec 14 shipped ShipStation orders, subtract any
# already covered by existing Sage queue jobs, validate SKUs against the full
# items catalog, and print the recovery scope. Inserts NOTHING.
$ErrorActionPreference = 'Stop'

# ---- creds ----
$envVars = @{}
Get-Content "$PSScriptRoot\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $envVars[$k.Trim()] = $v.Trim() }
$pair = "$($envVars['SHIPSTATION_API_KEY']):$($envVars['SHIPSTATION_API_SECRET'])"
$ssH = @{ Authorization = "Basic $([Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes($pair)))" }

$sup = @{}
Get-Content "$PSScriptRoot\sage_bridge\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $sup[$k.Trim()] = $v.Trim() }
$sh = @{ apikey = $sup['SUPABASE_KEY']; Authorization = "Bearer $($sup['SUPABASE_KEY'])" }
$sbase = $sup['SUPABASE_URL'].TrimEnd('/') + '/rest/v1'

# ---- items catalog (paginated) ----
$items = @{}
$off = 0
do {
    $batch = Invoke-RestMethod -Uri "$sbase/items?select=item_id,description&limit=1000&offset=$off" -Headers $sh -TimeoutSec 30
    $batch | ForEach-Object { $items[$_.item_id.Trim().ToUpper()] = $_.description }
    $off += 1000
} while ($batch.Count -eq 1000)
Write-Host "items loaded: $($items.Count)"

# ---- aliases ----
$aliases = @{}
(Invoke-RestMethod -Uri "$sbase/item_aliases?select=alias,item_id" -Headers $sh -TimeoutSec 30) | ForEach-Object {
    $aliases[$_.alias.Trim().ToUpper()] = $_.item_id.Trim() }
Write-Host "aliases loaded: $($aliases.Count)"

# ---- already-entered order numbers: scan done create payloads for [order#] tags ----
$doneJobs = Invoke-RestMethod -Uri "$sbase/sage_order_queue?job_type=eq.create&status=eq.done&select=payload,created_at,sage_order_no&order=created_at.desc&limit=300" -Headers $sh -TimeoutSec 60
$covered = @{}
foreach ($j in $doneJobs) {
    foreach ($l in $j.payload.lines) {
        if ("$($l.description)" -match '^\[([^\]]+)\]') {
            $covered[$Matches[1]] = $j.sage_order_no
        }
    }
}
Write-Host "order numbers already in Sage SOs: $($covered.Count)"

# ---- shipped orders ----
$stores = @{}
try {
    (Invoke-RestMethod -Uri "https://ssapi.shipstation.com/stores" -Headers $ssH -TimeoutSec 30) | ForEach-Object { $stores[$_.storeId] = $_.storeName }
} catch { Write-Host "stores fetch failed (channel fallback to order# regex): $_" }

function Get-Channel($o) {
    $num = "$($o.orderNumber)"
    $src = "$($o.advancedOptions.source)"
    $storeName = "$($stores[$o.advancedOptions.storeId])"
    foreach ($cand in @($src, $storeName)) {
        $cl = $cand.ToLower()
        if ($cl -match 'amazon') { return 'Amazon' }
        if ($cl -match 'ebay') { return 'eBay' }
    }
    if ($num -match '^\d{3}-\d{7}-\d{7}$') { return 'Amazon' }
    if ($num -match '^\d{2}-\d{5}-\d{5}$') { return 'eBay' }
    if ($storeName) { return $storeName }
    if ($src) { return $src }
    return 'ShipStation'
}

$all = @()
$page = 1
do {
    $r = Invoke-RestMethod -Uri "https://ssapi.shipstation.com/orders?orderStatus=shipped&pageSize=200&page=$page&sortBy=ModifyDate&sortDir=DESC" -Headers $ssH -TimeoutSec 60
    $all += $r.orders
    $page++
} while ($r.orders.Count -eq 200 -and $page -le 5)
Write-Host "total shipped orders in SS: $($all.Count)"

# scope: shipDate or modifyDate on 2026-12-14
$scope = $all | Where-Object {
    "$($_.shipDate)".StartsWith('2026-12-14') -or "$($_.modifyDate)".StartsWith('2026-12-14')
}
Write-Host "shipped/modified 2026-12-14: $($scope.Count)"

$recovery = @()
$skipped = @()
foreach ($o in $scope) {
    if ($covered.ContainsKey("$($o.orderNumber)")) {
        $skipped += "  SKIP $($o.orderNumber) -> already in SO $($covered[$o.orderNumber]) ($($o.shipTo.name))"
    } else {
        $recovery += $o
    }
}
Write-Host "`n=== already covered (excluded) ==="
$skipped | ForEach-Object { Write-Host $_ }
Write-Host "`n=== recovery set: $($recovery.Count) orders ==="

$problems = @()
$lineCount = 0
foreach ($o in ($recovery | Sort-Object orderNumber)) {
    $chan = Get-Channel $o
    foreach ($it in $o.items) {
        $lineCount++
        $sku = "$($it.sku)".Trim()
        $raw = $sku
        if ($chan -eq 'Amazon') { $sku = $sku -replace '^AM', 'ATV' }
        $aliased = ''
        if ($aliases.ContainsKey($sku.ToUpper())) { $aliased = $aliases[$sku.ToUpper()]; $sku = $aliased }
        $status = 'ok'
        if (-not $sku) { $status = 'EMPTY-SKU'; $problems += "EMPTY SKU in $($o.orderNumber): $($it.name)" }
        elseif (-not $items.ContainsKey($sku.ToUpper())) { $status = 'UNKNOWN'; $problems += "UNKNOWN SKU [$sku] in $($o.orderNumber): $($it.name)" }
        if ($null -eq $it.unitPrice) { $problems += "NO PRICE in $($o.orderNumber): $sku" }
        if ($status -ne 'ok' -or $aliased) {
            Write-Host ("  [{0}] {1} -> {2} ({3}) x{4} @ {5}  in {6}" -f $status, $raw, $sku, $(if($aliased){'aliased'}else{'noalias'}), $it.quantity, $it.unitPrice, $o.orderNumber)
        }
    }
}
Write-Host "`nlines total: $lineCount"
if ($problems) {
    Write-Host "`n!!! PROBLEMS - fix before inserting:" -ForegroundColor Red
    $problems | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
} else {
    Write-Host "`nAll lines validate clean." -ForegroundColor Green
}
$recovery | Export-Clixml -Path "$PSScriptRoot\recovery_orders.xml"
Write-Host "saved recovery order objects to recovery_orders.xml"
