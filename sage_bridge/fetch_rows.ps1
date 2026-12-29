# fetch_rows.ps1 - clean-domain Supabase REST read for the bridge.
# The bridge's Sage COM session can silently corrupt PowerShell's own web
# plumbing (200 + full JSON body, zero parsed rows - 2026-12-28). This
# helper runs in a fresh process so the fetch+parse happen in a clean
# AppDomain; rows are written to -Out as JSON. Prefix ERR: marks failure.
#
# NOTE: always serialize through the PIPELINE - `ConvertTo-Json -InputObject
# $rows` binds the collection as ONE object and emits the useless
# {"value":[...],"Count":N} envelope instead of a real JSON array.
param([Parameter(Mandatory=$true)][string]$Uri,
      [Parameter(Mandatory=$true)][string]$Key,
      [Parameter(Mandatory=$true)][string]$Out)
try {
    $H = @{ apikey = $Key; Authorization = "Bearer $Key"; 'Content-Type' = 'application/json' }
    $r = Invoke-RestMethod -Uri $Uri -Headers $H -TimeoutSec 20
    # PS 5.1 IRM can wrap a JSON array as ONE object {value:[...],Count:N}
    # instead of real rows - unwrap it or the consumer gets the envelope.
    if ($null -ne $r -and $r.PSObject.Properties.Name -contains 'value') {
        $rows = @($r.value)
    } else {
        $rows = @($r)
    }
    if ($rows.Count -eq 0) {
        [IO.File]::WriteAllText($Out, '[]')
    } else {
        [IO.File]::WriteAllText($Out, ($rows | ConvertTo-Json -Depth 12 -Compress))
    }
} catch {
    [IO.File]::WriteAllText($Out, 'ERR:' + $_.Exception.Message)
}
