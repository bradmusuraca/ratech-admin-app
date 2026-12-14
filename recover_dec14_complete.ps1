# Stage 3 - replicate the app's "Mark Complete" for the recovery order:
# packed=required on every line (everything physically shipped 12/14), then
# queue build_assembly + create_invoice jobs exactly as the app would.
$ErrorActionPreference = 'Stop'

$sup = @{}
Get-Content "$PSScriptRoot\sage_bridge\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $sup[$k.Trim()] = $v.Trim() }
$key = $sup['SUPABASE_KEY']
$sh = @{ apikey = $key; Authorization = "Bearer $key" }
$sbase = $sup['SUPABASE_URL'].TrimEnd('/') + '/rest/v1'
$KEY32 = '5f2d717f4cdfa5747681d49a6a8b222d'

# ---- current packing row ----
$row = @(Invoke-RestMethod -Uri "$sbase/open_orders?order_key=eq.$KEY32&select=order_key,status,sage_order_no,lines" -Headers $sh -TimeoutSec 30)
if (-not $row.Count) { throw "packing row missing" }
$o = $row[0]
if ($o.status -eq "complete") { Write-Host "packing row already complete - skipping patch" }
$soNo = "$($o.sage_order_no)"
if (-not $soNo) { throw "no sage_order_no on the packing row yet" }
Write-Host "packing row: SO $soNo, status $($o.status), $($o.lines.Count) lines"

# ---- build the updated lines (packed = required; assembly lines built_qty = packed) ----
$newLines = @()
$builds = @()
foreach ($l in $o.lines) {
    $isAsm = [bool]$l.assembly
    $packed = [double]$l.qty_required
    $nl = [ordered]@{
        item_id      = "$($l.item_id)"
        description  = "$($l.description)".Trim()
        qty_required = $l.qty_required
        qty_packed   = $packed
    }
    if ($isAsm) {
        $nl['assembly'] = $true
        $nl['built_qty'] = $packed
        $builds += [ordered]@{
            item_id     = "$($l.item_id)"
            qty         = $packed
            description = "$($l.description)".Trim()
        }
    }
    $newLines += $nl
}
Write-Host "assembly lines needing builds: $($builds.Count)"

# ---- PATCH the packing row ----
$patch = @{
    lines      = $newLines
    status     = 'complete'
    packed_by  = 'Devin recovery'
    updated_at = 'now()'
} | ConvertTo-Json -Depth 8 -Compress
$patch | Out-File -Encoding ascii "$PSScriptRoot\recovery_pack_patch.json"
Invoke-RestMethod -Uri "$sbase/open_orders?order_key=eq.$KEY32" -Method Patch -Headers ($sh + @{ 'Content-Type' = 'application/json' }) -Body ([IO.File]::ReadAllText("$PSScriptRoot\recovery_pack_patch.json")) -TimeoutSec 30 | Out-Null
Write-Host "packing row marked complete"

# ---- queue build_assembly ----
function Sha8([string]$s) {
    $sha = [System.Security.Cryptography.SHA1]::Create()
    return ([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($s))) -replace '-', '').ToLower().Substring(0, 8)
}
$prefix = $KEY32.Substring(0, 20)
$asmCanon = ($builds | ForEach-Object { "$($_.item_id);$($_.qty)" }) -join '|'
$asmKey = "$prefix-asm-$(Sha8 $asmCanon)"
$existing = @(Invoke-RestMethod -Uri "$sbase/sage_order_queue?order_key=eq.$asmKey&select=order_key" -Headers $sh -TimeoutSec 20)
if ($existing) {
    Write-Host "build job $asmKey already exists - skipping insert"
} else {
    $asmPayload = [ordered]@{
        parent_order = $KEY32
        lines        = $builds
    }
    $asmRow = @([ordered]@{
        order_key = $asmKey
        job_type  = 'build_assembly'
        status    = 'pending'
        payload   = $asmPayload
    })
    $asmRow | ConvertTo-Json -Depth 8 -Compress | Out-File -Encoding ascii "$PSScriptRoot\recovery_asm_row.json"
    $resp = & curl.exe -s -X POST "$sbase/sage_order_queue" -H "apikey: $key" -H "Authorization: Bearer $key" -H "Content-Type: application/json" -H "Prefer: return=representation" -d "@$PSScriptRoot\recovery_asm_row.json"
    if ("$resp" -match $asmKey) { Write-Host "build job queued: $asmKey" } else { throw "build insert failed: $resp" }
}

# ---- queue create_invoice ----
$invLines = @()
foreach ($l in $newLines) {
    $invLines += [ordered]@{ item_id = $l.item_id; quantity = $l.qty_packed }
}
$invCanon = ($invLines | ForEach-Object { "$($_.item_id);$($_.quantity)" }) -join '|'
$invKey = "$prefix-inv-$(Sha8 $invCanon)"
$existing2 = @(Invoke-RestMethod -Uri "$sbase/sage_order_queue?order_key=eq.$invKey&select=order_key" -Headers $sh -TimeoutSec 20)
if ($existing2) {
    Write-Host "invoice job $invKey already exists - skipping insert"
} else {
    $invPayload = [ordered]@{
        sage_order_no = $soNo
        parent_order  = $KEY32
        lines         = $invLines
    }
    $invRow = @([ordered]@{
        order_key = $invKey
        job_type  = 'create_invoice'
        status    = 'pending'
        payload   = $invPayload
    })
    $invRow | ConvertTo-Json -Depth 8 -Compress | Out-File -Encoding ascii "$PSScriptRoot\recovery_inv_row.json"
    $resp2 = & curl.exe -s -X POST "$sbase/sage_order_queue" -H "apikey: $key" -H "Authorization: Bearer $key" -H "Content-Type: application/json" -H "Prefer: return=representation" -d "@$PSScriptRoot\recovery_inv_row.json"
    if ("$resp2" -match $invKey) { Write-Host "invoice job queued: $invKey" } else { throw "invoice insert failed: $resp2" }
}
Write-Host "`nall queued - the bridge will build assemblies then invoice SO $soNo"
