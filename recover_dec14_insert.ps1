# Stage 2 - build the consolidated sales-order payload from the recovery set
# (exactly what build_shipstation_order_invoice + build_sage_sales_orders +
# transactions_from_sage_df would have produced), write the queue row +
# open_orders row JSON files, and POST them to Supabase.
$ErrorActionPreference = 'Stop'

$sup = @{}
Get-Content "$PSScriptRoot\sage_bridge\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $sup[$k.Trim()] = $v.Trim() }
$sh = @{ apikey = $sup['SUPABASE_KEY']; Authorization = "Bearer $($sup['SUPABASE_KEY'])" }
$sbase = $sup['SUPABASE_URL'].TrimEnd('/') + '/rest/v1'

$recovery = Import-Clixml -Path "$PSScriptRoot\recovery_orders.xml"
if (-not $recovery) { throw "recovery_orders.xml missing - run recover_dec14_scan.ps1 first" }

# ---- items + aliases ----
$items = @{}
$off = 0
do {
    $batch = Invoke-RestMethod -Uri "$sbase/items?select=item_id,description&limit=1000&offset=$off" -Headers $sh -TimeoutSec 30
    $batch | ForEach-Object { $items[$_.item_id.Trim().ToUpper()] = $_.description }
    $off += 1000
} while ($batch.Count -eq 1000)
$aliases = @{}
(Invoke-RestMethod -Uri "$sbase/item_aliases?select=alias,item_id" -Headers $sh -TimeoutSec 30) | ForEach-Object {
    $aliases[$_.alias.Trim().ToUpper()] = $_.item_id.Trim() }

# ---- stores for channel detection ----
$envVars = @{}
Get-Content "$PSScriptRoot\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $envVars[$k.Trim()] = $v.Trim() }
$pair = "$($envVars['SHIPSTATION_API_KEY']):$($envVars['SHIPSTATION_API_SECRET'])"
$ssH = @{ Authorization = "Basic $([Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes($pair)))" }
$stores = @{}
try { (Invoke-RestMethod -Uri "https://ssapi.shipstation.com/stores" -Headers $ssH -TimeoutSec 30) | ForEach-Object { $stores[$_.storeId] = $_.storeName } } catch {}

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

function CsvSafe($v) {
    $s = ("$v" -replace '\s+', ' ')
    $s = $s -replace '(\d)"', '$1in'
    return $s.Replace('"', "'")
}

function FmtDate($value) {
    if (-not $value) { return '' }
    if ("$value" -match '^(\d{4})-(\d{2})-(\d{2})') {
        return "$([int]$Matches[2])/$([int]$Matches[3])/$([int]$Matches[1])"
    }
    return "$value"
}

# ---- assertion: none of these order numbers may exist in ANY create payload ----
$allCreates = Invoke-RestMethod -Uri "$sbase/sage_order_queue?job_type=eq.create&select=payload&limit=500" -Headers $sh -TimeoutSec 60
$seen = @{}
foreach ($j in $allCreates) {
    foreach ($l in $j.payload.lines) {
        if ("$($l.description)" -match '^\[([^\]]+)\]') { $seen[$Matches[1]] = $true }
    }
}
$conflicts = @($recovery | Where-Object { $seen.ContainsKey("$($_.orderNumber)") })
if ($conflicts) {
    $conflicts | ForEach-Object { Write-Host "CONFLICT: $($_.orderNumber) already in a create payload" -ForegroundColor Red }
    throw "refusing to double-post - remove conflicts first"
}

# ---- build lines ----
$lines = @()
$txFirst = $null
foreach ($o in ($recovery | Sort-Object orderNumber)) {
    $chan = Get-Channel $o
    $st = $o.shipTo
    $parts = @()
    if ($st.name) { $parts += $st.name }
    if ($st.street1) { $parts += $st.street1 }
    if ($st.street2) { $parts += $st.street2 }
    $csz = (($st.city, $st.state, $st.postalCode | Where-Object { $_ }) -join ' ')
    if ($csz) { $parts += $csz }
    $shipStr = ($parts -join ', ')

    $orderDate = FmtDate $o.orderDate
    $shipBy = if ($o.shipByDate) { FmtDate $o.shipByDate } else { FmtDate $o.shipDate }
    $svc = if ($o.requestedShippingService) { "$($o.requestedShippingService)" } else { "$($o.serviceCode)" }
    if (-not $txFirst) {
        $txFirst = @{
            order_date = $orderDate
            ship_by    = $shipBy
            ship_via   = (CsvSafe $svc)
            note       = "$chan order via ShipStation API | status: shipped | labels printed 12/14 - SO re-queued after validation outage"
        }
    }
    foreach ($it in $o.items) {
        $sku = "$($it.sku)".Trim()
        if ($chan -eq 'Amazon') { $sku = $sku -replace '^AM', 'ATV' }
        if ($aliases.ContainsKey($sku.ToUpper())) { $sku = $aliases[$sku.ToUpper()] }
        $qty = $it.quantity
        $price = [double]$it.unitPrice
        $total = [math]::Round(([double]$qty) * $price, 2)
        $amount = -[math]::Abs($total)
        $sageDesc = $items[$sku.ToUpper()]
        if (-not $sageDesc) { $sageDesc = "$($it.name)".Trim() }
        $desc = CsvSafe ("[$($o.orderNumber)] $shipStr - $sageDesc")
        if ($desc.Length -gt 160) { $desc = $desc.Substring(0, 160) }
        $lines += [ordered]@{
            amount      = $amount
            item_id     = $sku
            quantity    = $qty
            tax_type    = '1'
            gl_account  = '30500'
            unit_price  = $price
            description = $desc
        }
    }
}
Write-Host "built $($lines.Count) lines"

# duplicate item check (bridge invoice collapses repeats - informational)
$dupe = $lines | Group-Object item_id | Where-Object { $_.Count -gt 1 }
if ($dupe) {
    Write-Host "items appearing on multiple lines:" -ForegroundColor Yellow
    $dupe | ForEach-Object { Write-Host "  $($_.Name) x$($_.Count)" -ForegroundColor Yellow }
}

# ---- order_key: sha256 canonical (same 32-char hex shape the app produces) ----
$canonical = "100B|ShipStation Orders|$($txFirst.order_date)|" + (($lines | ForEach-Object { "$($_.item_id);$($_.quantity);$($_.unit_price)" }) -join '|')
$sha = [System.Security.Cryptography.SHA256]::Create()
$key = ([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($canonical))) -replace '-', '').ToLower().Substring(0, 32)
Write-Host "order_key: $key"

# collision check
$existing = Invoke-RestMethod -Uri "$sbase/sage_order_queue?order_key=eq.$key&select=order_key" -Headers $sh -TimeoutSec 30
if ($existing) { throw "order_key $key already exists in queue - already inserted?" }
$existingOo = Invoke-RestMethod -Uri "$sbase/open_orders?order_key=eq.$key&select=order_key" -Headers $sh -TimeoutSec 30
if ($existingOo) { throw "order_key $key already exists in open_orders - already inserted?" }

# ---- queue payload ----
$payload = [ordered]@{
    lines           = $lines
    terms           = 'Net Due'
    tax_id          = ''
    ship_by         = $txFirst.ship_by
    ship_via        = ($txFirst.ship_via.Substring(0, [math]::Min(12, $txFirst.ship_via.Length)))
    order_key       = $key
    ar_account      = '12000'
    order_date      = $txFirst.order_date
    customer_id     = '100B'
    customer_po     = 'ShipStation Orders'
    ship_to_zip     = ''
    ship_to_city    = ''
    ship_to_name    = ''
    internal_note   = (CsvSafe $txFirst.note)
    ship_to_line1   = ''
    ship_to_line2   = ''
    ship_to_state   = ''
    ship_to_country = ''
}
$queueRow = @([ordered]@{
    order_key = $key
    job_type  = 'create'
    status    = 'pending'
    payload   = $payload
})
$queueRow | ConvertTo-Json -Depth 10 -Compress | Out-File -Encoding ascii "$PSScriptRoot\recovery_queue_row.json"

# ---- open_orders packing row ----
$ooLines = @()
foreach ($l in $lines) {
    $ooLines += [ordered]@{
        item_id      = $l.item_id
        description  = $items[$l.item_id.ToUpper()]
        qty_required = $l.quantity
        qty_packed   = $null
    }
}
$ooRow = @([ordered]@{
    order_key   = $key
    customer_id = '100B'
    customer_po = 'ShipStation Orders'
    status      = 'open'
    lines       = $ooLines
})
$ooRow | ConvertTo-Json -Depth 10 -Compress | Out-File -Encoding ascii "$PSScriptRoot\recovery_oo_row.json"
Write-Host "wrote recovery_queue_row.json + recovery_oo_row.json"

# ---- POST both ----
$keyHdr = $sup['SUPABASE_KEY']
Write-Host "`n--- posting queue row ---"
& curl.exe -s -X POST "$sbase/sage_order_queue" -H "apikey: $keyHdr" -H "Authorization: Bearer $keyHdr" -H "Content-Type: application/json" -H "Prefer: return=representation" -d "@$PSScriptRoot\recovery_queue_row.json" | Out-File -Encoding ascii "$PSScriptRoot\recovery_post_result.txt"
Get-Content "$PSScriptRoot\recovery_post_result.txt" | Select-Object -First 5
Write-Host "`n--- posting open_orders row ---"
& curl.exe -s -X POST "$sbase/open_orders" -H "apikey: $keyHdr" -H "Authorization: Bearer $keyHdr" -H "Content-Type: application/json" -H "Prefer: return=representation" -d "@$PSScriptRoot\recovery_oo_row.json"
Write-Host "`ndone - watch the bridge for the create job"
