# cleanup_test.ps1 - delete test artifacts from Sage:
#   - 3 numberless invoices with PO TESTBACKORDER (bo_probe)
#   - SO 57440 (bo_probe test, closed)
#   - invoice 088494 + SO 57402 (Dec 12 end-to-end test, PO TESTDELETE1212)
# Deleting an invoice reverses its GL/inventory effects; deleting the SOs
# after removes the shells. Read-verify each step.
$ErrorActionPreference = 'Continue'
$out = 'C:\sage_bridge\cleanup_test.txt'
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

function Delete-InvoicesByPo([string]$po) {
    $invList = $company.Factories.SalesInvoiceFactory.List()
    $ife   = [Sage.Peachtree.API.Collections.Generic.FilterExpression]
    $iflt  = $ife::Equal($ife::Property('SalesInvoice.CustomerPurchaseOrderNumber'), $ife::Constant($po))
    $imods = [Sage.Peachtree.API.Collections.Generic.LoadModifiers]::Create()
    $imods.Filters = $iflt
    $invList.Load($imods)
    $n = 0
    foreach ($iv in @($invList)) {
        try {
            $full = $company.Factories.SalesInvoiceFactory.Load($iv.Key)
            $ref = "$($full.ReferenceNumber)"
            $da = $full.IsDeleteAllowed
            W "  invoice ref='$ref' PO='$po' IsDeleteAllowed=$da"
            if ($da) {
                $full.Delete() | Out-Null
                W "    DELETED"
                $n++
            } else {
                W "    skip - delete not allowed"
            }
        } catch { W "    err: $($_.Exception.Message)" }
    }
    if (-not @($invList).Count) { W "  no invoices found with PO '$po'" }
    return $n
}

function Delete-SoByNo([string]$no) {
    $list = $company.Factories.SalesOrderFactory.List()
    $fe   = [Sage.Peachtree.API.Collections.Generic.FilterExpression]
    $flt  = $fe::Equal($fe::Property('SalesOrder.ReferenceNumber'), $fe::Constant($no))
    $mods = [Sage.Peachtree.API.Collections.Generic.LoadModifiers]::Create()
    $mods.Filters = $flt
    $list.Load($mods)
    $hit = $list | Select-Object -First 1
    if (-not $hit) { W "  SO $no not in list (already gone)"; return }
    try {
        $so = $company.Factories.SalesOrderFactory.Load($hit.Key)
        $da = $so.IsDeleteAllowed
        W "  SO $no IsDeleteAllowed=$da IsClosed=$($so.IsClosed)"
        if ($da) {
            $so.Delete() | Out-Null
            W "    DELETED"
        } else { W "    skip - delete not allowed" }
    } catch { W "    err: $($_.Exception.Message)" }
}

W '--- TESTBACKORDER invoices ---'
$n1 = Delete-InvoicesByPo 'TESTBACKORDER'
W "--- SO 57440 ---"
Delete-SoByNo '57440'
W '--- TESTDELETE1212 invoices (Dec 12 test, inv 088494) ---'
$n2 = Delete-InvoicesByPo 'TESTDELETE1212'
W "--- SO 57402 ---"
Delete-SoByNo '57402'

try { $session.End() } catch { }
W 'done'
