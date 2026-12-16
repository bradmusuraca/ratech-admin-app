# bo_verify.ps1 - settled-state check after SmartPosting lag:
# SO 57440 close state + shipped qtys, and the test invoices' real numbers.
$ErrorActionPreference = 'Continue'
$out = 'C:\sage_bridge\bo_verify.txt'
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

# ---- SO 57440 settled state ----
$list = $company.Factories.SalesOrderFactory.List()
$fe   = [Sage.Peachtree.API.Collections.Generic.FilterExpression]
$flt  = $fe::Equal($fe::Property('SalesOrder.ReferenceNumber'), $fe::Constant('57440'))
$mods = [Sage.Peachtree.API.Collections.Generic.LoadModifiers]::Create()
$mods.Filters = $flt
$list.Load($mods)
$hit = $list | Select-Object -First 1
if (-not $hit) {
    W 'SO 57440 NOT IN LIST - fully invoiced orders may drop out of the open list'
    W '(that itself would confirm close-on-full-shipment)'
} else {
    $so = $company.Factories.SalesOrderFactory.Load($hit.Key)
    W "SO 57440: IsClosed=$($so.IsClosed)"
    foreach ($l in $so.SalesOrderLines) {
        W "  '$($l.Description)' qty=$([decimal]$l.Quantity) shipped=$([decimal]$l.QuantityShipped)"
    }
}

# ---- recent invoices - find the test ones ----
W '--- invoices dated today ---'
try {
    $invList = $company.Factories.SalesInvoiceFactory.List()
    $ife   = [Sage.Peachtree.API.Collections.Generic.FilterExpression]
    $iflt  = $ife::Equal($ife::Property('SalesInvoice.CustomerPurchaseOrderNumber'), $ife::Constant('TESTBACKORDER'))
    $imods = [Sage.Peachtree.API.Collections.Generic.LoadModifiers]::Create()
    $imods.Filters = $iflt
    $invList.Load($imods)
    $count = 0
    foreach ($iv in $invList) {
        W "  inv '$($iv.ReferenceNumber)' PO='$($iv.CustomerPurchaseOrderNumber)'"
        $count++
    }
    W "  TESTBACKORDER invoice count: $count"
} catch { W "invoice list err: $($_.Exception.Message)" }

try { $session.End() } catch { }
W 'done'
