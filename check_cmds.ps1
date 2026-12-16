$ErrorActionPreference = 'Stop'
$sup = @{}
Get-Content "$PSScriptRoot\sage_bridge\.env" | ForEach-Object { $k,$v = $_ -split '=',2; $sup[$k.Trim()] = $v.Trim() }
$key = $sup['SUPABASE_KEY']
$url = $sup['SUPABASE_URL'].TrimEnd('/')
$h = @{ apikey = $key; Authorization = "Bearer $key" }
$rows = Invoke-RestMethod -Uri "$url/rest/v1/sage_commands?select=id,created_at,status,command&order=id.desc&limit=15" -Headers $h -TimeoutSec 30
foreach ($r in $rows) {
    $c = $r.command
    if ($c.Length -gt 90) { $c = $c.Substring(0,90) + '...' }
    Write-Host ("#$($r.id) [$($r.status)] $($r.created_at) :: $c")
}
