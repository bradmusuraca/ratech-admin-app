# bo_probe.ps1 - backorder mechanics test: can one sales order feed MULTIPLE
# partial invoices, staying open until fully shipped?
# Test SO: 6111 x5 + 6103 x3 (customer 100B, PO TESTBACKORDER)
#   inv1: ship 6111 x2 only          -> expect SO open, shipped (2, 0)
#   inv2: ship 6111 x3 + 6103 x1     -> expect SO open, shipped (5, 1)
#   inv3: ship 6103 x2               -> expect SO CLOSED, shipped (5, 3)
# Mirrors the bridge's New-SalesInvoice calls exactly. Cleans up nothing -
# test artifacts are for Brad/office to inspect + delete in Sage.
$ErrorActionPreference = 'Continue'
$out = 'C:\sage_bridge\bo_probe.txt'
function W($m) { $m | Out-File $out -Append }
"" | Out-File $out
"=== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File $out

Get-Content 'C:\sage_bridge\.env' | ForEach-Object {
    if ($_ -match '^\s*#' -or $_ -notmatch '=') { return }
    $k, $v = $_ -split '=', 2
    [Environment]::SetEnvironmentVariable($k.Trim(), $v.Trim(), 'Process')
}
$APP_ID = $env:SAGE_APP_ID
$COMPANY_NAME = if ($env:SAGE_COMPANY) { $env:SAGE_COMPANY } else { 'RATECH' }
$SAGE_BASE = 'C:\Program Files (x86)\Sage'
[AppDomain]::CurrentDomain.add_AssemblyResolve({
    param($sender, $e)
    $name = ($e.Name -split ',')[0]
    $hit = Get-ChildItem $SAGE_BASE -Recurse -Filter "$name.dll" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($hit) { return [Reflection.Assembly]::LoadFrom($hit.FullName) }
    return $null
})
[Reflection.Assembly]::LoadFrom("$SAGE_BASE\Peachtree\API\Sage.Peachtree.API.dll") | Out-Null

$session = New-Object Sage.Peachtree.API.PeachtreeSession
$session.Begin($APP_ID)
$cid = $session.CompanyList() | Where-Object {
    $_.CompanyName -ieq $COMPANY_NAME -or $_.DatabaseName -ieq $COMPANY_NAME
} | Select-Object -First 1
if (-not $cid) { $cid = $session.CompanyList() | Where-Object { $_.CompanyName -match 'RATECH' } | Select-Object -First 1 }
$auth = $session.RequestAccess($cid)
$company = $session.Open($cid)
W "company open OK"

$itemKeys = @{}
$ilist = $company.Factories.InventoryItemFactory.List()
$ilist.Load()
foreach ($it in $ilist) {
    $iid = "$($it.ID)"
    if (-not $itemKeys.ContainsKey($iid)) { $itemKeys[$iid] = $it.Key }
}
$custList = $company.Factories.CustomerFactory.List()
$custList.Load()
$custKey = ($custList | Where-Object { "$($_.ID)" -eq '100B' } | Select-Object -First 1).Key

function Reload-So([string]$no) {
    $list = $company.Factories.SalesOrderFactory.List()
    $fe   = [Sage.Peachtree.API.Collections.Generic.FilterExpression]
    $flt  = $fe::Equal($fe::Property('SalesOrder.ReferenceNumber'), $fe::Constant($no))
    $mods = [Sage.Peachtree.API.Collections.Generic.LoadModifiers]::Create()
    $mods.Filters = $flt
    $list.Load($mods)
    $hit = $list | Select-Object -First 1
    if (-not $hit) { return $null }
    return $company.Factories.SalesOrderFactory.Load($hit.Key)
}

function Dump-SoState([string]$no, [string]$tag) {
    $s = Reload-So $no
    if (-not $s) { W "  [$tag] SO $no not in list (closed or gone)"; return }
    W "  [$tag] IsClosed=$($s.IsClosed)"
    foreach ($l in $s.SalesOrderLines) {
        W "    '$($l.Description)' qty=$([decimal]$l.Quantity) shipped=$([decimal]$l.QuantityShipped)"
    }
}

# ---- create test SO ----
$so = $company.Factories.SalesOrderFactory.Create()
$so.CustomerReference = $custKey
$so.CustomerPurchaseOrderNumber = 'TESTBACKORDER'
$so.Date = Get-Date
$ln1 = $so.AddLine()
$ln1.InventoryItemReference = $itemKeys['6111']
$ln1.Description = 'bo test stock 6111'
$ln1.Quantity = [decimal]5
$ln1.UnitPrice = [decimal]1.0
$ln1.Amount = [decimal]5.0
$ln1.SalesTaxType = 1
$ln2 = $so.AddLine()
$ln2.InventoryItemReference = $itemKeys['6103']
$ln2.Description = 'bo test stock 6103'
$ln2.Quantity = [decimal]3
$ln2.UnitPrice = [decimal]1.0
$ln2.Amount = [decimal]3.0
$ln2.SalesTaxType = 1
$so.ReferenceNumber = "$($company.Services.ReferenceNumber.TakeNextSalesOrderNumber())"
try {
    $so.Save()
    W "test SO created: $($so.ReferenceNumber)"
} catch {
    W "CREATE FAILED: $($_.Exception.Message)"
    try { $session.End() } catch { }
    W 'done'
    return
}
$testNo = "$($so.ReferenceNumber)"
Dump-SoState $testNo 'created'

# ---- invoice helper mirroring the bridge ----
function New-PartialInvoice([string]$soNo, [hashtable]$shipMap) {
    # shipMap: description-fragment -> qty to ship this round (0 = skip line)
    $s = Reload-So $soNo
    if (-not $s) { W '  invoice: SO not found!'; return $null }
    $inv = $company.Factories.SalesInvoiceFactory.Create()
    $inv.CustomerReference = $s.CustomerReference
    $inv.CustomerPurchaseOrderNumber = $s.CustomerPurchaseOrderNumber
    $inv.Date = Get-Date
    try { $inv.ShipDate = Get-Date } catch { }
    $lines = 0
    foreach ($soLn in @($s.SalesOrderLines)) {
        $d = "$($soLn.Description)"
        $qty = [decimal]0
        foreach ($frag in $shipMap.Keys) {
            if ($d -like "*$frag*") { $qty = [decimal]$shipMap[$frag] }
        }
        if ($qty -le 0) { continue }
        try {
            $invLn = $inv.AddSalesOrderLine($soLn)
            $invLn.Quantity = $qty
            $invLn.Amount = $qty * [decimal]$invLn.UnitPrice
            $lines++
            W "    invoiced '$d' x$qty"
        } catch {
            W "    AddSalesOrderLine '$d' FAIL: $($_.Exception.Message)"
        }
    }
    if (-not $lines) { W '  no lines - skipping save'; return $null }
    try {
        $invNo = "$($company.Services.ReferenceNumber.TakeNextInvoiceNumber())"
        if ($invNo) { $inv.ReferenceNumber = $invNo.Trim() }
    } catch { }
    try {
        $inv.Save()
        W "  INVOICE SAVED: $($inv.ReferenceNumber)"
        return "$($inv.ReferenceNumber)"
    } catch {
        $ex = $_.Exception
        while ($ex.InnerException) { $ex = $ex.InnerException }
        W "  INVOICE SAVE FAIL: $($ex.Message)"
        return $null
    }
}

W '--- round 1: ship 6111 x2 only ---'
$i1 = New-PartialInvoice $testNo @{ '6111' = 2 }
Dump-SoState $testNo 'after inv1'

W '--- round 2: ship 6111 x3 remainder + 6103 x1 partial ---'
$i2 = New-PartialInvoice $testNo @{ '6111' = 3; '6103' = 1 }
Dump-SoState $testNo 'after inv2'

W '--- round 3: ship 6103 x2 remainder ---'
$i3 = New-PartialInvoice $testNo @{ '6103' = 2 }
Dump-SoState $testNo 'after inv3'

W "test artifacts: SO $testNo, invoices $i1 $i2 $i3 (customer 100B, PO TESTBACKORDER)"
try { $session.End() } catch { }
W 'done'
