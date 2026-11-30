# taskdiag2.ps1 - inspect open-company state + schema version.
$ErrorActionPreference = 'Continue'
$out = 'C:\sage_bridge\task_diag2.txt'
function W($m) { $m | Out-File $out -Append }
"" | Out-File $out
"=== $(Get-Date -Format 'HH:mm:ss') ===" | Out-File $out

Get-Content 'C:\sage_bridge\.env' | ForEach-Object {
    if ($_ -match '^\s*#' -or $_ -notmatch '=') { return }
    $k, $v = $_ -split '=', 2
    [Environment]::SetEnvironmentVariable($k.Trim(), $v.Trim(), 'Process')
}
$APP_ID    = $env:SAGE_APP_ID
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
$list = @($session.CompanyList())
$cid = $list | Where-Object { $_.DatabaseName -ieq 'ratech1' } | Select-Object -First 1
W "cid: $($cid.CompanyName) path=[$($cid.Path)] schema=$($cid.SchemaVersion) guid=$($cid.Guid)"
try { $oc = $session.LookupOpenedCompany($cid); W "LookupOpenedCompany -> $($oc | Format-List | Out-String)" } catch { W "LookupOpenedCompany FAIL: $($_.Exception.Message)" }
try { W "VerifyAccess -> $($session.VerifyAccess($cid))" } catch { W "VerifyAccess FAIL: $($_.Exception.Message)" }
try { $session.End() } catch {}
W 'done'
