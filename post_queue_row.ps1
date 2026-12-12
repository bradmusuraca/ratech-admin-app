# POST a queue row JSON file directly to the sage_order_queue PostgREST
# endpoint — same write path the app uses, no SQL quoting issues.
param([Parameter(Mandatory=$true)][string]$JsonFile,
      [string]$Table = 'sage_order_queue')
$envVars = @{}
Get-Content 'sage_bridge\.env' | ForEach-Object { $k,$v = $_ -split '=',2; $envVars[$k.Trim()] = $v.Trim() }
$key = $envVars['SUPABASE_KEY']
$base = $envVars['SUPABASE_URL'].TrimEnd('/') + '/rest/v1'
& curl.exe -s -X POST "$base/$Table" -H "apikey: $key" -H "Authorization: Bearer $key" -H "Content-Type: application/json" -H "Prefer: return=representation" -d "@$JsonFile"
