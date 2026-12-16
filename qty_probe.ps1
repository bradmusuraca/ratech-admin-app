# qty_probe.ps1 - reproduce the qty_update "quantity needs to be calculated"
# failure on a throwaway sales order and isolate what Save() actually wants.
# Creates its own test SO, runs experiments, deletes it. Runs on the Sage PC.
$ErrorActionPreference = 'Continue'
$out = 'C:\sage_bridge\qty_probe.txt'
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

# ---- create throwaway SO: customer 100B, item 6111 x2 @ 1.00 ----
$so = $company.Factories.SalesOrderFactory.Create()
$so.CustomerReference = Resolve-Ref $company.Factories.CustomerFactory '100B'
$so.CustomerPurchaseOrderNumber = 'QTYPROBE'
$so.Date = Get-Date
$ln = $so.AddLine()
if (-not $ln) { $ln = $so.SalesOrderLines.Add() }
$ln.InventoryItemReference = Resolve-Ref $company.Factories.InventoryItemFactory '6111'
$ln.Description = 'qty probe test line'
$ln.Quantity = [decimal]2
$ln.UnitPrice = [decimal]1.0
$ln.Amount = [decimal]2.0
$ln.SalesTaxType = 1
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

# ---- dump line object methods once ----
$methods = $ln.GetType().GetMethods() | Where-Object { -not $_.IsSpecialName } | Select-Object -ExpandProperty Name -Unique
W "line methods: $($methods -join ', ')"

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

function Experiment([string]$name, [scriptblock]$body) {
    W "--- $name ---"
    try {
        $s = Reload-TestSo
        $l = @($s.SalesOrderLines)[0]
        & $body $s $l
        $s.Save()
        $q = @($s.SalesOrderLines)[0].Quantity
        $a = @($s.SalesOrderLines)[0].Amount
        W "  SAVE OK - qty now $q amount $a"
    } catch {
        W "  FAIL: $($_.Exception.Message)"
    }
}

# A: quantity only (current bridge behavior)
Experiment 'A: set Quantity=1 only' {
    param($s, $l)
    $l.Quantity = [decimal]1
}
# restore to 2 for next experiment baseline
try {
    $s = Reload-TestSo
    @($s.SalesOrderLines)[0].Quantity = [decimal]2
    @($s.SalesOrderLines)[0].Amount = [decimal]2
    $s.Save()
    W "baseline restored to qty 2"
} catch { W "baseline restore FAIL: $($_.Exception.Message)" }

# B: quantity + amount consistent
Experiment 'B: set Quantity=1 and Amount=qty*price' {
    param($s, $l)
    $l.Quantity = [decimal]1
    $l.Amount = [decimal]1 * [decimal]$l.UnitPrice
}
try {
    $s = Reload-TestSo
    @($s.SalesOrderLines)[0].Quantity = [decimal]2
    @($s.SalesOrderLines)[0].Amount = [decimal]2
    $s.Save()
} catch { }

# C: quantity + Validate()
Experiment 'C: set Quantity=1 then line Validate()' {
    param($s, $l)
    $l.Quantity = [decimal]1
    $l.Validate() | Out-Null
}
try {
    $s = Reload-TestSo
    @($s.SalesOrderLines)[0].Quantity = [decimal]2
    @($s.SalesOrderLines)[0].Amount = [decimal]2
    $s.Save()
} catch { }

# D: zero quantity with zero amount
Experiment 'D: set Quantity=0 Amount=0' {
    param($s, $l)
    $l.Quantity = [decimal]0
    $l.Amount = [decimal]0
}

# E: zero quantity then delete the line instead
Experiment 'E: remove line entirely' {
    param($s, $l)
    try {
        $l.Delete() | Out-Null
        W '  (line.Delete() called)'
    } catch {
        W "  (line.Delete failed: $($_.Exception.Message) - trying collection remove)"
        try { $s.SalesOrderLines.Remove($l) | Out-Null } catch { W "  (remove failed: $($_.Exception.Message))" }
    }
}

# ---- cleanup: delete the throwaway SO ----
try {
    $s = Reload-TestSo
    $s.Delete() | Out-Null
    W "test SO $testNo deleted"
} catch {
    W "CLEANUP FAIL - SO $testNo may still exist: $($_.Exception.Message)"
}

try { $session.End() } catch { }
W 'done'
