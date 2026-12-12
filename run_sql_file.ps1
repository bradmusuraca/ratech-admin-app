# Run arbitrary SQL from a FILE against Supabase via exec_sql — avoids the
# command-line quote-stripping that corrupts double quotes in -Query strings.
#   powershell -ExecutionPolicy Bypass -File run_sql_file.ps1 -FilePath some.sql
param([Parameter(Mandatory=$true)][string]$FilePath)
$Query = Get-Content $FilePath -Raw
$envVars = @{}
Get-Content 'sage_bridge\.env' | ForEach-Object { $k,$v = $_ -split '=',2; $envVars[$k.Trim()] = $v.Trim() }
$h = @{ apikey = $envVars['SUPABASE_KEY']; Authorization = "Bearer $($envVars['SUPABASE_KEY'])"; 'Content-Type'='application/json' }
$base = $envVars['SUPABASE_URL'].TrimEnd('/') + '/rest/v1'
try {
    Invoke-RestMethod -Method Post -Uri "$base/rpc/exec_sql" -Headers $h `
        -Body (@{ query = $Query } | ConvertTo-Json) | ConvertTo-Json -Depth 10
} catch {
    $resp = $_.ErrorDetails.Message
    if ($resp) { Write-Error $resp } else { throw }
}
