$errs = $null
$toks = $null
[System.Management.Automation.Language.Parser]::ParseFile(
    "$PSScriptRoot\sage_bridge\bridge.ps1", [ref]$toks, [ref]$errs) | Out-Null
if ($errs -and @($errs).Count) {
    foreach ($e in $errs) { Write-Host "ERR line $($e.Extent.StartLineNumber): $($e.Message)" }
} else {
    Write-Host 'parse OK - no syntax errors'
}
