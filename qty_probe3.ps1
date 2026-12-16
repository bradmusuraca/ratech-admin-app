# qty_probe3.ps1 - isolate the MarkForDeletion save failure on a throwaway
# 2-line sales order. Tests deletion variants until one saves cleanly.
$ErrorActionPreference = 'Continue'
$out = 'C:\sage_bridge\qty_probe3.txt'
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

function Resolve-Ref($factory, [string]$id) {
    $list = $factory.List()
    $list.Load()
    $hit = $list | Where-Object { "$($_.ID)" -eq $id } | Select-Object -First 1
    if (-not $hit) { $hit = $list | Where-Object { "$($_.Number)" -eq $id } | Select-Object -First 1 }
    if (-not $hit) { throw "No entity '$id'" }
    return $hit.Key
}

# ---- create throwaway SO: customer 100B, 6111 x2 AND 6103 x3 (two lines) ----
$so = $company.Factories.SalesOrderFactory.Create()
$so.CustomerReference = Resolve-Ref $company.Factories.CustomerFactory '100B'
$so.CustomerPurchaseOrderNumber = 'QTYPROBE3'
$so.Date = Get-Date
$ln1 = $so.AddLine()
$ln1.InventoryItemReference = Resolve-Ref $company.Factories.InventoryItemFactory '6111'
$ln1.Description = 'probe line one'
$ln1.Quantity = [decimal]2
$ln1.UnitPrice = [decimal]1.0
$ln1.Amount = [decimal]2.0
$ln1.SalesTaxType = 1
$ln2 = $so.AddLine()
$ln2.InventoryItemReference = Resolve-Ref $company.Factories.InventoryItemFactory '6103'
$ln2.Description = 'probe line two'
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

function Reload-TestSo {
    $list = $company.Factories.SalesOrderFactory.List()
    $fe   = [Sage.Peachtree.API.Collections.Generic.FilterExpression]
    $flt  = $fe::Equal($fe::Property('SalesOrder.ReferenceNumber'), $fe::Constant($script:testNo))
    $mods = [Sage.Peachtree.API.Collections.Generic.LoadModifiers]::Create()
    $mods.Filters = $flt
    $list.Load($mods)
    $hit = $list | Select-Object -First 1
    return $company.Factories.SalesOrderFactory.Load($hit.Key)
}

# ---- collection methods ----
try {
    $s = Reload-TestSo
    $cm = $s.SalesOrderLines.GetType().GetMethods() | Where-Object { -not $_.IsSpecialName } | Select-Object -ExpandProperty Name -Unique
    W "collection methods: $($cm -join ', ')"
    $ct = $s.SalesOrderLines.GetType().FullName
    W "collection type: $ct"
} catch { W "collection introspect err: $($_.Exception.Message)" }

# ---- Exp A: MarkForDeletion alone on line 2 (index 1) ----
W '--- A: MarkForDeletion line 2, save ---'
try {
    $s = Reload-TestSo
    $lines = @($s.SalesOrderLines)
    W "  line count before: $($lines.Count)"
    $lines[1].MarkForDeletion() | Out-Null
    W "  marked; IsDeleted=$($lines[1].IsDeleted)"
    $s.Save()
    W '  SAVE OK'
    $s2 = Reload-TestSo
    W "  line count after reload: $(@($s2.SalesOrderLines).Count)"
} catch {
    W "  FAIL: $($_.Exception.Message)"
}

# ---- Exp B: zero qty+amount first, then MarkForDeletion ----
W '--- B: qty=0 amount=0 + MarkForDeletion ---'
try {
    $s = Reload-TestSo
    $lines = @($s.SalesOrderLines)
    W "  line count now: $($lines.Count)"
    if ($lines.Count -ge 2) {
        $lines[1].Quantity = [decimal]0
        $lines[1].Amount = [decimal]0
        $lines[1].MarkForDeletion() | Out-Null
        $s.Save()
        W '  SAVE OK'
    } else { W '  (already 1 line - A may have worked)' }
} catch {
    W "  FAIL: $($_.Exception.Message)"
}

# ---- Exp C: CalculateQuantity on deletion line ----
W '--- C: MarkForDeletion + CalculateQuantity + CalculateAmount ---'
try {
    $s = Reload-TestSo
    $lines = @($s.SalesOrderLines)
    if ($lines.Count -ge 2) {
        $lines[1].MarkForDeletion() | Out-Null
        try { $lines[1].CalculateQuantity() | Out-Null; W '  CalculateQuantity ok' } catch { W "  CalculateQuantity err: $($_.Exception.Message)" }
        try { $lines[1].CalculateAmount() | Out-Null; W '  CalculateAmount ok' } catch { W "  CalculateAmount err: $($_.Exception.Message)" }
        $s.Save()
        W '  SAVE OK'
    } else { W '  (already 1 line)' }
} catch {
    W "  FAIL: $($_.Exception.Message)"
}

# ---- Exp D: Validate the line after marking ----
W '--- D: MarkForDeletion + Validate ---'
try {
    $s = Reload-TestSo
    $lines = @($s.SalesOrderLines)
    if ($lines.Count -ge 2) {
        $lines[1].MarkForDeletion() | Out-Null
        try { $lines[1].Validate() | Out-Null; W '  Validate ok' } catch { W "  Validate err: $($_.Exception.Message)" }
        $s.Save()
        W '  SAVE OK'
    } else { W '  (already 1 line)' }
} catch {
    W "  FAIL: $($_.Exception.Message)"
}

# ---- cleanup ----
try {
    $s = Reload-TestSo
    $s.Delete() | Out-Null
    W "test SO $testNo deleted"
} catch {
    W "CLEANUP FAIL - SO $testNo may still exist: $($_.Exception.Message)"
}
try { $session.End() } catch { }
W 'done'
