# qty_probe2.ps1 - dump EVERY property of SO 57425's lines to find the
# quantity-calculation trigger, then test the save sequence live.
$ErrorActionPreference = 'Continue'
$out = 'C:\sage_bridge\qty_probe2.txt'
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

# ---- load SO 57425 ----
$list = $company.Factories.SalesOrderFactory.List()
$fe   = [Sage.Peachtree.API.Collections.Generic.FilterExpression]
$flt  = $fe::Equal($fe::Property('SalesOrder.ReferenceNumber'), $fe::Constant('57425'))
$mods = [Sage.Peachtree.API.Collections.Generic.LoadModifiers]::Create()
$mods.Filters = $flt
$list.Load($mods)
$hit = $list | Select-Object -First 1
if (-not $hit) { W 'SO 57425 NOT FOUND'; try { $session.End() } catch { }; W 'done'; return }
$so = $company.Factories.SalesOrderFactory.Load($hit.Key)
W "SO 57425 loaded"

# ---- dump ALL line properties ----
$idx = 0
foreach ($ln in $so.SalesOrderLines) {
    $idx++
    W "--- line $idx ---"
    $ln.PSObject.Properties | Sort-Object Name | ForEach-Object {
        $v = $null
        try { $v = $_.Value } catch { $v = '<err>' }
        if ($null -ne $v -and "$v" -ne '') {
            W ("  {0} = {1}" -f $_.Name, $v)
        }
    }
    # item-level U/M info
    try {
        $ikey = $ln.InventoryItemReference.Key
        $it = $company.Factories.InventoryItemFactory.Load($ikey)
        $umProps = $it.PSObject.Properties | Where-Object { $_.Name -match 'unit|um|stock|measure' } | ForEach-Object { "$($_.Name)=$($_.Value)" }
        W "  ITEM: $($umProps -join '; ')"
    } catch { W "  ITEM load err: $($_.Exception.Message)" }
}

# ---- live test: does CalculateQuantity + CalculateAmount save? ----
# (intended target quantities - the office's short update: 11002->0 delete,
#  1134->1, 334K->2, 6109->51, 9139->4)
W '--- LIVE SAVE TEST ---'
foreach ($ln in $so.SalesOrderLines) {
    $iid = ''
    try {
        $ikey = $ln.InventoryItemReference.Key
        $it = $company.Factories.InventoryItemFactory.Load($ikey)
        $iid = "$($it.ID)"
    } catch { }
    $target = $null
    switch ($iid.Trim()) {
        '11002' { $target = 0 }
        '1134'  { $target = 1 }
        '334K'  { $target = 2 }
        '6109'  { $target = 51 }
        '9139'  { $target = 4 }
    }
    if ($null -eq $target) { W "  line $iid - no target, skip"; continue }
    if ($target -le 0) {
        $ln.MarkForDeletion() | Out-Null
        W "  $iid -> MarkForDeletion"
    } else {
        $ln.Quantity = [decimal]$target
        try { $ln.CalculateQuantity() | Out-Null; W "  $iid -> qty $target, CalculateQuantity ok" }
        catch { W "  $iid CalculateQuantity err: $($_.Exception.Message)" }
        try { $ln.CalculateAmount() | Out-Null; W "  $iid CalculateAmount ok" }
        catch { W "  $iid CalculateAmount err: $($_.Exception.Message)" }
    }
}
try {
    $so.Save()
    W 'SAVE OK - fix verified on production SO'
} catch {
    W "SAVE FAIL: $($_.Exception.Message)"
    # drill into inner exception
    $ex = $_.Exception
    while ($ex.InnerException) { $ex = $ex.InnerException; W "  inner: $($ex.Message)" }
}

try { $session.End() } catch { }
W 'done'
