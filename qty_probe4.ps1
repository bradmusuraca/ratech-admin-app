# qty_probe4.ps1 - reproduce the exact production scenario: same 5 items as
# SO 57425, same quantities, same update logic (delete 11002, re-set others).
# Then bisect which step triggers 'quantity needs to be calculated'.
$ErrorActionPreference = 'Continue'
$out = 'C:\sage_bridge\qty_probe4.txt'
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

# item_id -> (qty, price) replicating SO 57425 exactly
$spec = @(
    @{ id='11002'; qty=10; price=7.70 },
    @{ id='1134';  qty=1;  price=7.93 },
    @{ id='334K';  qty=2;  price=78.40 },
    @{ id='6109';  qty=51; price=4.25 },
    @{ id='9139';  qty=4;  price=49.20 }
)

function New-TestSo {
    $so = $company.Factories.SalesOrderFactory.Create()
    $so.CustomerReference = Resolve-Ref $company.Factories.CustomerFactory '100B'
    $so.CustomerPurchaseOrderNumber = 'QTYPROBE4'
    $so.Date = Get-Date
    foreach ($row in $spec) {
        $ln = $so.AddLine()
        try {
            $ln.InventoryItemReference = Resolve-Ref $company.Factories.InventoryItemFactory $row.id
        } catch {
            W "  item $($row.id) resolve FAIL: $($_.Exception.Message)"
            continue
        }
        $ln.Description = "probe $($row.id)"
        $ln.Quantity = [decimal]$row.qty
        $ln.UnitPrice = [decimal]$row.price
        $ln.Amount = [decimal]($row.qty * $row.price)
        $ln.SalesTaxType = 1
    }
    $so.ReferenceNumber = "$($company.Services.ReferenceNumber.TakeNextSalesOrderNumber())"
    $so.Save()
    return "$($so.ReferenceNumber)"
}

function Line-By-Desc($so, [string]$frag) {
    foreach ($l in $so.SalesOrderLines) {
        if ("$($l.Description)" -like "*$frag*") { return $l }
    }
    return $null
}

function Cleanup-So([string]$no) {
    try {
        $s = Reload-So $no
        if ($s) { $s.Delete() | Out-Null; W "test SO $no deleted" }
    } catch { W "cleanup $no err: $($_.Exception.Message)" }
}

# ============ Test 1: exact production replication ============
W '--- T1: exact replication - delete 11002, reset others + CalculateAmount ---'
$n1 = $null
try {
    $n1 = New-TestSo
    W "test SO created: $n1"
    $s = Reload-So $n1
    foreach ($l in $s.SalesOrderLines) {
        $d = "$($l.Description)"
        if ($d -like '*11002*') {
            $l.MarkForDeletion() | Out-Null
            W '  11002 marked for deletion'
        } else {
            # same-value rewrite, as the bridge does
            $q = [decimal]$l.Quantity
            $l.Quantity = $q
            try { $l.CalculateAmount() | Out-Null } catch { W "  CalcAmount err on '$d': $($_.Exception.Message)" }
        }
    }
    $s.Save()
    W '  SAVE OK - replication did NOT reproduce (interesting!)'
} catch {
    W "  REPRODUCED: $($_.Exception.Message)"
}

# ============ Test 2: deletion only, no other line touched ============
W '--- T2: delete 11002 only, touch nothing else ---'
$n2 = $null
try {
    $n2 = New-TestSo
    W "test SO created: $n2"
    $s = Reload-So $n2
    $l = Line-By-Desc $s '11002'
    $l.MarkForDeletion() | Out-Null
    $s.Save()
    W '  SAVE OK'
} catch {
    W "  FAIL: $($_.Exception.Message)"
}

# ============ Test 3: kit line quantity rewrite alone ============
W '--- T3: rewrite kit line 334K qty only ---'
$n3 = $null
try {
    $n3 = New-TestSo
    W "test SO created: $n3"
    $s = Reload-So $n3
    $l = Line-By-Desc $s '334K'
    $l.Quantity = [decimal]2
    try { $l.CalculateAmount() | Out-Null; W '  CalcAmount ok' } catch { W "  CalcAmount err: $($_.Exception.Message)" }
    $s.Save()
    W '  SAVE OK'
} catch {
    W "  FAIL: $($_.Exception.Message)"
}

# ============ Test 4: 6109 (qty 51) rewrite alone ============
W '--- T4: rewrite 6109 qty only ---'
$n4 = $null
try {
    $n4 = New-TestSo
    W "test SO created: $n4"
    $s = Reload-So $n4
    $l = Line-By-Desc $s '6109'
    $l.Quantity = [decimal]51
    try { $l.CalculateAmount() | Out-Null; W '  CalcAmount ok' } catch { W "  CalcAmount err: $($_.Exception.Message)" }
    $s.Save()
    W '  SAVE OK'
} catch {
    W "  FAIL: $($_.Exception.Message)"
}

foreach ($n in @($n1, $n2, $n3, $n4)) { if ($n) { Cleanup-So $n } }
try { $session.End() } catch { }
W 'done'
