# qty_probe6.ps1 - decisive test: is deleting the FIRST line of a sales order
# the problem? A: delete line 0. B: delete line 1 (control, probe3 succeeded).
$ErrorActionPreference = 'Continue'
$out = 'C:\sage_bridge\qty_probe6.txt'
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

function New-TwoLineSo {
    $so = $company.Factories.SalesOrderFactory.Create()
    $so.CustomerReference = $custKey
    $so.CustomerPurchaseOrderNumber = 'QTYPROBE6'
    $so.Date = Get-Date
    $ln1 = $so.AddLine()
    $ln1.InventoryItemReference = $itemKeys['6111']
    $ln1.Description = 'probe line first'
    $ln1.Quantity = [decimal]2
    $ln1.UnitPrice = [decimal]1.0
    $ln1.Amount = [decimal]2.0
    $ln1.SalesTaxType = 1
    $ln2 = $so.AddLine()
    $ln2.InventoryItemReference = $itemKeys['6103']
    $ln2.Description = 'probe line second'
    $ln2.Quantity = [decimal]3
    $ln2.UnitPrice = [decimal]1.0
    $ln2.Amount = [decimal]3.0
    $ln2.SalesTaxType = 1
    $so.ReferenceNumber = "$($company.Services.ReferenceNumber.TakeNextSalesOrderNumber())"
    $so.Save()
    return "$($so.ReferenceNumber)"
}

function Try-DeleteLine([int]$idx, [string]$label) {
    W "--- $label ---"
    $n = $null
    try {
        $n = New-TwoLineSo
        W "  test SO $n created"
        $s = Reload-So $n
        $lines = @($s.SalesOrderLines)
        $lines[$idx].MarkForDeletion() | Out-Null
        $s.Save()
        $s2 = Reload-So $n
        W "  SAVE OK - lines after: $(@($s2.SalesOrderLines).Count)"
    } catch {
        $ex = $_.Exception
        while ($ex.InnerException) { $ex = $ex.InnerException }
        W "  FAIL innermost: $($ex.Message)"
    }
    if ($n) {
        try {
            $s = Reload-So $n
            if ($s) { $s.Delete() | Out-Null }
        } catch { W "  cleanup err: $($_.Exception.Message)" }
    }
}

Try-DeleteLine 1 'B-control: delete SECOND line (probe3 replication)'
Try-DeleteLine 0 'A: delete FIRST line'

try { $session.End() } catch { }
W 'done'
