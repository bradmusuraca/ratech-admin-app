# qty_probe5.ps1 - bisect: which companion line makes deleting 11002 fail?
# Each test: 2-line SO (11002 + one other item), delete 11002, try save.
$ErrorActionPreference = 'Continue'
$out = 'C:\sage_bridge\qty_probe5.txt'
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

# cache item keys once
$itemKeys = @{}
$ilist = $company.Factories.InventoryItemFactory.List()
$ilist.Load()
foreach ($it in $ilist) {
    $iid = "$($it.ID)"
    if (-not $itemKeys.ContainsKey($iid)) { $itemKeys[$iid] = $it.Key }
}
W "item list cached: $($itemKeys.Count) items"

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

function New-TwoLineSo([string]$id2) {
    $so = $company.Factories.SalesOrderFactory.Create()
    $so.CustomerReference = $custKey
    $so.CustomerPurchaseOrderNumber = 'QTYPROBE5'
    $so.Date = Get-Date
    $ln1 = $so.AddLine()
    $ln1.InventoryItemReference = $itemKeys['11002']
    $ln1.Description = 'probe del target'
    $ln1.Quantity = [decimal]2
    $ln1.UnitPrice = [decimal]7.70
    $ln1.Amount = [decimal]15.40
    $ln1.SalesTaxType = 1
    $ln2 = $so.AddLine()
    $ln2.InventoryItemReference = $itemKeys[$id2]
    $ln2.Description = "probe companion $id2"
    $ln2.Quantity = [decimal]1
    $ln2.UnitPrice = [decimal]5.0
    $ln2.Amount = [decimal]5.0
    $ln2.SalesTaxType = 1
    $so.ReferenceNumber = "$($company.Services.ReferenceNumber.TakeNextSalesOrderNumber())"
    $so.Save()
    return "$($so.ReferenceNumber)"
}

foreach ($companion in @('1134', '334K', '6109', '9139', '6111')) {
    W "--- companion $companion ---"
    $n = $null
    try {
        $n = New-TwoLineSo $companion
        W "  test SO $n created"
        $s = Reload-So $n
        foreach ($l in $s.SalesOrderLines) {
            if ("$($l.Description)" -like '*del target*') {
                $l.MarkForDeletion() | Out-Null
            }
        }
        $s.Save()
        W '  DELETE+SAVE OK'
    } catch {
        $msg = $_.Exception.Message
        $ex = $_.Exception
        while ($ex.InnerException) { $ex = $ex.InnerException }
        if ("$($ex.Message)" -ne "$msg") { $msg = "$msg || innermost: $($ex.Message)" }
        W "  FAIL: $msg"
    }
    if ($n) {
        try {
            $s = Reload-So $n
            if ($s) { $s.Delete() | Out-Null; W "  cleaned up $n" }
        } catch { W "  cleanup err: $($_.Exception.Message)" }
    }
}

# also: what args does CalculateAmount/CalculateQuantity take?
try {
    $so = $company.Factories.SalesOrderFactory.Create()
    $ln = $so.AddLine()
    foreach ($mn in @('CalculateAmount', 'CalculateQuantity')) {
        $ms = $ln.GetType().GetMethods() | Where-Object { $_.Name -eq $mn }
        foreach ($m in $ms) {
            $ps = ($m.GetParameters() | ForEach-Object { "$($_.ParameterType.Name) $($_.Name)" }) -join ', '
            W "$mn overload: ($ps)"
        }
    }
} catch { W "introspect err: $($_.Exception.Message)" }

try { $session.End() } catch { }
W 'done'
