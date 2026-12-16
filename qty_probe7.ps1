# qty_probe7.ps1 - direct controlled test on the real SO 57425.
# The only real change needed: delete the 11002 line (qty 10, nothing packed).
# Drills the FULL inner-exception chain on failure - the bridge only logs the
# outer message, which may be hiding the real cause.
$ErrorActionPreference = 'Continue'
$out = 'C:\sage_bridge\qty_probe7.txt'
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

function Drill-Err($err) {
    $ex = $err.Exception
    $depth = 0
    while ($ex -and $depth -lt 6) {
        W "    [$depth] $($ex.GetType().Name): $($ex.Message)"
        $ex = $ex.InnerException
        $depth++
    }
}

# --- A: MarkForDeletion the 11002 line (Smart Sleeve, qty 10), save ---
W '--- A: MarkForDeletion 11002 line only ---'
$doneA = $false
try {
    $s = Reload-So '57425'
    if (-not $s) { W '  SO 57425 NOT FOUND - invoiced?'; try { $session.End() } catch { }; W 'done'; return }
    $found = $false
    foreach ($l in $s.SalesOrderLines) {
        $d = "$($l.Description)"
        $q = [decimal]$l.Quantity
        W "  line: '$d' qty=$q amt=$($l.Amount)"
        if ($d -like '*Smart Sleeve*' -and $q -eq 10) {
            $l.MarkForDeletion() | Out-Null
            W "  -> marked for deletion (IsDeleted=$($l.IsDeleted))"
            $found = $true
        }
    }
    if (-not $found) { W '  11002 line NOT FOUND - already deleted?' }
    else {
        $s.Save()
        W '  SAVE OK - production fix achieved via MarkForDeletion'
        $doneA = $true
    }
} catch {
    W '  SAVE FAIL - full chain:'
    Drill-Err $_
}

# --- B: fallback - qty=0 + amount=0 THEN MarkForDeletion ---
if (-not $doneA) {
    W '--- B: zero the line first, then MarkForDeletion ---'
    try {
        $s = Reload-So '57425'
        foreach ($l in $s.SalesOrderLines) {
            if ("$($l.Description)" -like '*Smart Sleeve*') {
                $l.Quantity = [decimal]0
                $l.Amount = [decimal]0
                $l.MarkForDeletion() | Out-Null
                W '  zeroed + marked'
            }
        }
        $s.Save()
        W '  SAVE OK'
    } catch {
        W '  SAVE FAIL - full chain:'
        Drill-Err $_
    }
}

try { $session.End() } catch { }
W 'done'
