# Ratech -> Sage 50 bridge (PowerShell + Sage.Peachtree.API managed .NET API).
# No Python, no SDK install, no COM registration ??? uses the API assembly
# already installed with Sage 50 at C:\Program Files (x86)\Sage\Peachtree\API.
#
# MUST run in 32-bit PowerShell (Sage is 32-bit):
#   C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe -ExecutionPolicy Bypass -File .\bridge.ps1
#
# First run probe.ps1 to verify the company opens and the app is authorized.

[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$ErrorActionPreference = 'Stop'

# Sage's managed API is 32-bit. If launched from 64-bit PowerShell, hand off
# to the SysWOW64 shell instead of dying on BadImageFormatException.
if ([Environment]::Is64BitProcess -and (Test-Path "$env:windir\SysWOW64\WindowsPowerShell\v1.0\powershell.exe")) {
    & "$env:windir\SysWOW64\WindowsPowerShell\v1.0\powershell.exe" -ExecutionPolicy Bypass -File $PSCommandPath
    exit $LASTEXITCODE
}

# Single instance. Two concurrent bridges corrupt each other's Sage COM
# sessions (enumeration errors, crashed processes) - historically the
# start_bridge watchdog spawned a second copy because its process-name
# check missed the AV-renamed sage_bridge_run.ps1. The mutex is the hard
# guarantee regardless of how the duplicate gets launched.
# Global\ prefix: an unprefixed mutex is SESSION-LOCAL - a bridge spawned by
# the Password-logon watchdog (session 0) and one spawned by the interactive
# logon task would each hold a different mutex and run side by side
# (2026-12-28: an invisible session-0 bridge owned the log for weeks).
$script:instanceMutex = New-Object System.Threading.Mutex($false, 'Global\RatechSageBridgeSingleInstance')
try { $script:gotMutex = $script:instanceMutex.WaitOne(0) }
catch [System.Threading.AbandonedMutexException] { $script:gotMutex = $true }
if (-not $script:gotMutex) {
    Write-Host "[x] another bridge instance is already running - exiting" -ForegroundColor Yellow
    exit 0
}

# ---- config ----
$envFile = Join-Path $PSScriptRoot '.env'
if (Test-Path $envFile) {
    Get-Content $envFile | ForEach-Object {
        if ($_ -match '^\s*#' -or $_ -notmatch '=') { return }
        $k, $v = $_ -split '=', 2
        [Environment]::SetEnvironmentVariable($k.Trim(), $v.Trim(), 'Process')
    }
}
$SUPABASE_URL   = $env:SUPABASE_URL.TrimEnd('/')
$SUPABASE_KEY   = $env:SUPABASE_KEY
$COMPANY_NAME   = $env:SAGE_COMPANY_NAME   # substring match on CompanyIdentifier CompanyName/DatabaseName/Path
$APP_ID         = if ($env:SAGE_APP_ID) { $env:SAGE_APP_ID } else { 'Ratech.OrderBridge.1.0' }
$POLL_SECONDS   = 5
if ($env:POLL_SECONDS) { $POLL_SECONDS = [int]$env:POLL_SECONDS }
$TABLE          = 'sage_order_queue'
$SAGE_BASE      = if ($env:SAGE_BASE_DIR) { $env:SAGE_BASE_DIR } else { 'C:\Program Files (x86)\Sage' }

# Capture console output to bridge_out.log regardless of how the process
# was launched (Task Scheduler runs it hidden with no stdout redirect).
try { Stop-Transcript | Out-Null } catch { }
try {
    Start-Transcript -Path (Join-Path $PSScriptRoot 'bridge_out.log') -Append | Out-Null
} catch {
    Write-Host "[!] transcript could not start: $_" -ForegroundColor Yellow
}

if (-not $SUPABASE_URL -or -not $SUPABASE_KEY -or -not $COMPANY_NAME) {
    Write-Host 'Missing SUPABASE_URL / SUPABASE_KEY / SAGE_COMPANY_NAME in .env' -ForegroundColor Red
    exit 1
}

# ---- load Sage.Peachtree.API with dependency resolution from the Sage tree ----
$script:resolveHandler = {
    param($sender, $e)
    $name = ($e.Name -split ',')[0]
    $hit = Get-ChildItem $SAGE_BASE -Recurse -Filter "$name.dll" -ErrorAction SilentlyContinue |
           Select-Object -First 1
    if ($hit) { return [Reflection.Assembly]::LoadFrom($hit.FullName) }
    return $null
}
[AppDomain]::CurrentDomain.add_AssemblyResolve($script:resolveHandler)
[Reflection.Assembly]::LoadFrom("$SAGE_BASE\Peachtree\API\Sage.Peachtree.API.dll") | Out-Null

function Headers {
    @{
        apikey        = $SUPABASE_KEY
        Authorization = "Bearer $SUPABASE_KEY"
        'Content-Type' = 'application/json'
    }
}

# Invoke-RestMethod in PS 5.1 can return a JSON array wrapped as ONE
# object instead of one element per row ??? flatten to real rows.
function Get-Rows($uri) {
    $r = Invoke-RestMethod -Uri $uri -Headers (Headers) -TimeoutSec 20
    $rows = @()
    if ($null -ne $r) { foreach ($x in $r) { $rows += $x } }
    return $rows
}

function Get-Pending {
    $uri = "$SUPABASE_URL/rest/v1/$TABLE`?status=eq.pending&order=created_at.asc&select=order_key,job_type,payload"
    Get-Rows $uri
}

# Launch a .ps1 with no console window. wscript (silent.vbs) creates none;
# plain powershell -WindowStyle Hidden still flashes the console briefly.
function Start-HiddenScript([string]$scriptPath) {
    $vbs = Join-Path $PSScriptRoot 'silent.vbs'
    if (Test-Path $vbs) {
        Start-Process wscript.exe -ArgumentList "`"$vbs`" `"$scriptPath`"" -WorkingDirectory $PSScriptRoot
    } else {
        Start-Process powershell -ArgumentList "-ExecutionPolicy Bypass -WindowStyle Hidden -File `"$scriptPath`"" -WorkingDirectory $PSScriptRoot
    }
}

function Claim-Order([string]$key) {
    $uri = "$SUPABASE_URL/rest/v1/$TABLE`?order_key=eq.$key&status=eq.pending"
    $h = Headers; $h['Prefer'] = 'return=representation'
    $body = @{ status = 'processing'; updated_at = 'now()' } | ConvertTo-Json
    $res = Invoke-RestMethod -Uri $uri -Method Patch -Headers $h -Body $body -TimeoutSec 20
    return @($res).Count -gt 0
}

function Finish-Order([string]$key, [string]$status, $soNo = $null, $err = $null) {
    $uri = "$SUPABASE_URL/rest/v1/$TABLE`?order_key=eq.$key"
    $body = @{ status = $status; sage_order_no = $soNo; error = $err; updated_at = 'now()' } | ConvertTo-Json
    Invoke-RestMethod -Uri $uri -Method Patch -Headers (Headers) -Body $body -TimeoutSec 20 | Out-Null
}

function Record-SoNumber([string]$key, [string]$soNo) {
    $uri = "$SUPABASE_URL/rest/v1/open_orders`?order_key=eq.$key"
    $body = @{ sage_order_no = $soNo; updated_at = 'now()' } | ConvertTo-Json
    try { Invoke-RestMethod -Uri $uri -Method Patch -Headers (Headers) -Body $body -TimeoutSec 20 | Out-Null }
    catch { Write-Host "  [!] open_orders update failed: $_" -ForegroundColor Yellow }
}

# ---- full-extraction support (migration read-only dump) ----
function Convert-Entity($obj, [int]$depth = 0) {
    if ($null -eq $obj) { return $null }
    $t = $obj.GetType()
    if ($obj -is [string] -or $t.IsPrimitive -or $obj -is [decimal] -or $obj -is [datetime] -or $t.IsEnum) {
        if ($obj -is [datetime]) { return $obj.ToString('yyyy-MM-ddTHH:mm:ss') }
        if ($t.IsEnum) { return $obj.ToString() }
        return $obj
    }
    if ($depth -gt 5) { return $obj.ToString() }
    if ($t.FullName -match 'PeachtreeSession|Factories\.|Company$' -and $depth -gt 0) { return $null }
    if ($obj -is [System.Collections.IEnumerable] -and -not ($obj -is [string])) {
        $arr = @()
        $i = 0
        foreach ($item in $obj) {
            if ($i -ge 500) { $arr += '_TRUNCATED_'; break }
            $arr += ,(Convert-Entity $item ($depth + 1))
            $i++
        }
        return ,$arr
    }
    if ($t.FullName -notmatch 'Sage\.Peachtree') { return $obj.ToString() }
    $h = [ordered]@{}
    foreach ($p in $t.GetProperties([Reflection.BindingFlags]::Public -bor [Reflection.BindingFlags]::Instance)) {
        if (-not $p.CanRead) { continue }
        if ($p.GetIndexParameters().Count -gt 0) { continue }
        try {
            $v = $p.GetValue($obj, $null)
            if ($null -ne $v) { $h[$p.Name] = Convert-Entity $v ($depth + 1) }
        } catch {}
    }
    return $h
}

function Invoke-Extraction($company, $payload) {
    # processes exactly one entity type per invocation, then requeues for the next.
    $OUT = 'C:\sage_bridge\extract'
    New-Item -ItemType Directory -Force -Path $OUT | Out-Null
    try { Add-Type -AssemblyName System.Web.Extensions } catch {}
    $js = New-Object System.Web.Script.Serialization.JavaScriptSerializer
    $js.MaxJsonLength = 2147483647
    $js.RecursionLimit = 100
    $ORDER = @('Account','Customer','Vendor','Employee','InventoryItem','PaymentTerms','SalesTaxCode','SalesTaxAgency','Job','Quote','Proposal','SalesOrder','PurchaseOrder','SalesInvoice','PurchaseInvoice','Receipt','CustomerPayment','Payment','CustomerCreditMemo','VendorCreditMemo','GeneralJournalEntry')
    $entity = "$($payload.entity)"
    if (-not $entity) { $entity = $ORDER[0] }
    $idx = [array]::IndexOf($ORDER, $entity)
    if ($idx -lt 0) { throw "unknown entity '$entity'" }
    $outFile = Join-Path $OUT ($entity + '.jsonl')
    $started = Get-Date
    $prop = $company.Factories.GetType().GetProperty($entity + 'Factory')
    if (-not $prop) {
        if ($idx + 1 -lt $ORDER.Count) { $script:extractNext = $ORDER[$idx + 1] } else { $script:extractNext = '' }
        return "no-factory for $entity"
    }
    $factory = $prop.GetValue($company.Factories, $null)
    try { $list = $factory.List() } catch { throw "PHASE-LIST: $($_.Exception.Message)" }
    try { $list.Load() } catch { throw "PHASE-LISTLOAD: $($_.Exception.Message)" }
    $n = 0
    $sw = New-Object System.IO.StreamWriter($outFile, $false, [System.Text.Encoding]::UTF8)
    $script:extractRowErrs = 0
    foreach ($item in $list) {
        try {
            $full = $null
            try { $full = $factory.Load($item.Key) } catch { $script:extractRowErrs++; try { $full = $factory.Load($item) } catch {} }
            $target = if ($full) { $full } else { $item }
            $h = Convert-Entity $target
            $sw.WriteLine($js.Serialize($h))
            $n++
        } catch {
            $sw.WriteLine($js.Serialize(@{ _error = "$($_.Exception.Message)" }))
        }
    }
    $sw.Close()
    $secs = [int]((Get-Date) - $started).TotalSeconds
    # manifest per type
    $maniFile = Join-Path $OUT 'manifest.json'
    $mani = @{}
    if (Test-Path $maniFile) {
        try {
            $existing = Get-Content $maniFile -Raw | ConvertFrom-Json
            $mani = @{}
            foreach ($pp in $existing.PSObject.Properties) { $mani[$pp.Name] = $pp.Value }
        } catch { $mani = @{} }
    }
    $mani[$entity] = @{ count = $n; seconds = $secs; at = (Get-Date -Format o) }
    ($mani | ConvertTo-Json -Depth 4) | Out-File $maniFile -Encoding utf8
    $script:extractNext = ''
    if ($idx + 1 -lt $ORDER.Count) { $script:extractNext = $ORDER[$idx + 1] }
    return "$entity : $n rows in ${secs}s"
}

function Enqueue-ExtractNext([string]$nextEntity) {
    if (-not $nextEntity) { return }
    try {
        $h = Headers
        $row = @{
            order_key = "extract-" + $nextEntity.ToLower() + "-" + (Get-Date -Format 'HHmmss')
            job_type  = 'extract_full'
            status    = 'pending'
            payload   = @{ entity = $nextEntity }
        }
        Invoke-RestMethod -Uri "$SUPABASE_URL/rest/v1/sage_order_queue" -Method Post `
            -Headers $h -ContentType 'application/json' `
            -Body (ConvertTo-Json -InputObject @($row) -Compress) -TimeoutSec 15 | Out-Null
    } catch { Write-Host "  [!] requeue failed: $_" -ForegroundColor Yellow }
}

# ---- Sage session ----
function Open-SageCompany {
    $session = New-Object Sage.Peachtree.API.PeachtreeSession
    Write-Host "  [.] begin..." -ForegroundColor DarkGray
    $session.Begin($APP_ID)
    # Exact match first ??? substring matching can grab the wrong company
    # (e.g. 'Precision Gasket / Ratech' also -matches 'RATECH').
    Write-Host "  [.] company list..." -ForegroundColor DarkGray
    $cid = $session.CompanyList() | Where-Object {
        $_.CompanyName -ieq $COMPANY_NAME -or $_.DatabaseName -ieq $COMPANY_NAME
    } | Select-Object -First 1
    if (-not $cid) {
        $cid = $session.CompanyList() | Where-Object {
            $_.CompanyName -match [regex]::Escape($COMPANY_NAME) -or
            $_.DatabaseName -match [regex]::Escape($COMPANY_NAME) -or
            $_.Path -match [regex]::Escape($COMPANY_NAME)
        } | Select-Object -First 1
    }
    if (-not $cid) {
        $session.End()
        throw "No company matching '$COMPANY_NAME'. Companies seen: " +
              (($session.CompanyList() | ForEach-Object { $_.CompanyName }) -join ', ')
    }
    # RequestAccess activates the grant for this session (VerifyAccess
    # alone only inspects it ??? Open fails with "Authentication failed").
    Write-Host "  [.] request access ($($cid.CompanyName))..." -ForegroundColor DarkGray
    $auth = $session.RequestAccess($cid)
    if ("$auth" -notmatch 'Grant|Allow|Success|Authorized') {
        $auth = $session.VerifyAccess($cid)
    }
    Write-Host "  [.] open..." -ForegroundColor DarkGray
    $company = $session.Open($cid)
    return @{ Session = $session; Company = $company }
}

# Resolve an entity's Key (EntityReference) by its ID, cached per sweep.
# NOTE: factory.List() returns an UNLOADED collection ??? .Load() first.
function Resolve-Ref($factory, [string]$id, $cache) {
    if ($cache.ContainsKey($id)) { return $cache[$id] }
    $list = $factory.List()
    $list.Load()
    $hit = $list | Where-Object { "$($_.ID)" -eq $id } | Select-Object -First 1
    if (-not $hit) {
        $hit = $list | Where-Object { "$($_.Number)" -eq $id } | Select-Object -First 1
    }
    if (-not $hit) { throw "No Sage entity with ID '$id'" }
    $cache[$id] = $hit.Key
    return $cache[$id]
}

function Trim-To([string]$s, [int]$n) { if ($s.Length -gt $n) { $s.Substring(0, $n) } else { $s } }

function New-SalesOrder($company, $payload, $refCache) {
    $so = $company.Factories.SalesOrderFactory.Create()
    $so.CustomerReference = Resolve-Ref $company.Factories.CustomerFactory "$($payload.customer_id)" $refCache.Customer
    $so.CustomerPurchaseOrderNumber = Trim-To "$($payload.customer_po)" 20
    if ($payload.order_date) {
        try { $so.Date = [datetime]$payload.order_date }
        catch { Write-Host "  [!] bad order_date '$($payload.order_date)' - using today" -ForegroundColor Yellow; $so.Date = Get-Date }
    }
    if ($payload.ship_by) {
        try { $so.ShipByDate = [datetime]$payload.ship_by }
        catch { Write-Host "  [!] bad ship_by '$($payload.ship_by)' - left blank" -ForegroundColor Yellow }
    }
    if ($payload.ship_via)   { $so.ShipVia = Trim-To "$($payload.ship_via)" 12 }
    if ($payload.internal_note) { $so.InternalNote = Trim-To "$($payload.internal_note)" 2000 }
    if ($payload.ship_to_name)    { $so.ShipToAddress.Name = Trim-To "$($payload.ship_to_name)" 39 }
    if ($payload.ship_to_line1)   { $so.ShipToAddress.Address.Address1 = Trim-To "$($payload.ship_to_line1)" 39 }
    if ($payload.ship_to_line2)   { $so.ShipToAddress.Address.Address2 = Trim-To "$($payload.ship_to_line2)" 39 }
    if ($payload.ship_to_city)    { $so.ShipToAddress.Address.City = Trim-To "$($payload.ship_to_city)" 25 }
    if ($payload.ship_to_state)   { $so.ShipToAddress.Address.State = Trim-To "$($payload.ship_to_state)" 4 }
    if ($payload.ship_to_zip)     { $so.ShipToAddress.Address.Zip = Trim-To "$($payload.ship_to_zip)" 12 }
    if ($payload.ship_to_country) { $so.ShipToAddress.Address.Country = Trim-To "$($payload.ship_to_country)" 15 }

    foreach ($line in $payload.lines) {
        $ln = $so.AddLine()
        if (-not $ln) { $ln = $so.SalesOrderLines.Add() }
        $ln.InventoryItemReference = Resolve-Ref $company.Factories.InventoryItemFactory "$($line.item_id)" $refCache.Item
        $sageDesc = Get-ItemDescription $company "$($line.item_id)" $refCache
        $ln.Description  = Trim-To "$(if ($sageDesc) { $sageDesc } else { $line.description })" 160
        $ln.Quantity     = [decimal]$line.quantity
        $ln.UnitPrice    = [decimal]$line.unit_price
        # penny-rounded: wholesale prices carry 3-4 decimals (3.558 x 3 =
        # 10.674) and Sage rejects sub-cent amounts - it stores the exact
        # price but rounds the line amount (verified by probe)
        $ln.Amount       = [math]::Round([decimal]$line.quantity * [decimal]$line.unit_price, 2)
        $ln.SalesTaxType = 1
        try { $ln.Validate() | Out-Null } catch { }
        if ($line.gl_account) {
            try { $ln.AccountReference = Resolve-Ref $company.Factories.AccountFactory "$($line.gl_account)" $refCache.Account }
            catch { Write-Host "  [!] G/L account $($line.gl_account) unresolved, using item default" -ForegroundColor Yellow }
        }
    }
    # Sage requires an explicit reference number ??? take the next one
    $so.ReferenceNumber = "$($company.Services.ReferenceNumber.TakeNextSalesOrderNumber())"
    $so.Save()
    $script:soList = $null   # new SO - invalidate the cached list
    return "$($so.ReferenceNumber)"
}

# ---- assembly support ----
# BOM sources (in order of preference):
#   bomlist.csv = Sage "Bill of Materials" list export ??? one row per component
#                 per revision; covers every assembly, built or not. The
#                 highest Revision Number wins.
#   bom.csv     = Sage "Inventory Assemblies Journal" export ??? only assemblies
#                 that were actually built in the export window; per-unit
#                 component qty = Quantity / Quantity Built.
# Returns @{ assemblyId -> @{ componentId -> qty }, "<id>_rev" -> revision }.
function Get-BomMap {
    $map = @{}
    $listPath = Join-Path $PSScriptRoot 'bomlist.csv'
    $jrnlPath = Join-Path $PSScriptRoot 'bom.csv'

    if (Test-Path $listPath) {
        Import-Csv $listPath | ForEach-Object {
            $aid = "$($_.'Assembly ID')".Trim().ToUpper()
            $rev = [int]"$($_.'Revision Number')"
            $cid2 = "$($_.'Component ID')".Trim().ToUpper()
            $cqty = [decimal]"$($_.'Component Qty Needed')"
            if (-not $aid -or -not $cid2) { return }
            if ($map.ContainsKey("${aid}_revnum") -and $map["${aid}_revnum"] -gt $rev) { return }
            if (-not $map.ContainsKey("${aid}_revnum") -or $map["${aid}_revnum"] -lt $rev) {
                $map[$aid] = @{}
                $map["${aid}_revnum"] = $rev
                $map["${aid}_rev"] = "$rev"
            }
            $map[$aid][$cid2] = $cqty
        }
        return $map
    }

    if (-not (Test-Path $jrnlPath)) { return $null }
    Import-Csv $jrnlPath | ForEach-Object {
        $aid = "$($_.'Assembly Item ID')".Trim().ToUpper()
        $built = [decimal]"$($_.'Quantity Built')"
        $cqty = [decimal]"$($_.Quantity)"
        $cid2 = "$($_.'Component Item ID')".Trim().ToUpper()
        if (-not $aid -or $built -eq 0 -or -not $cid2) { return }
        if (-not $map.ContainsKey($aid)) { $map[$aid] = @{} }
        $map[$aid][$cid2] = $cqty / $built
        $map["${aid}_rev"] = "$($_.'Revision Number Used')"
    }
    return $map
}

# Tag open_orders lines whose item is a Sage assembly item.
function Set-AssemblyFlags([string]$orderKey, $asmIds) {
    if (-not $asmIds.Count) { return }
    $uri = "$SUPABASE_URL/rest/v1/open_orders`?order_key=eq.$orderKey&select=lines"
    $row = (Invoke-RestMethod -Uri $uri -Headers (Headers) -TimeoutSec 20) | Select-Object -First 1
    if (-not $row) { return }
    $changed = $false
    foreach ($l in $row.lines) {
        if ($asmIds.ContainsKey("$($l.item_id)".Trim().ToUpper())) {
            $l | Add-Member -NotePropertyName assembly -NotePropertyValue $true -Force
            $changed = $true
        }
    }
    if ($changed) {
        $body = @{ lines = @($row.lines) } | ConvertTo-Json -Depth 8 -Compress
        Invoke-RestMethod -Uri "$SUPABASE_URL/rest/v1/open_orders`?order_key=eq.$orderKey" `
            -Method Patch -Headers (Headers) -Body $body -TimeoutSec 20 | Out-Null
    }
}

# Append a build to assembly_builds.csv in Sage's Assemblies Journal import
# layout (importable fields only, export order). Returns a warning string or $null.
# File writes can hit transient locks (OneDrive sync, AV scans) - retry.
function Write-WithRetry($path, $lines, [switch]$Overwrite) {
    for ($i = 0; $i -lt 5; $i++) {
        try {
            if ($Overwrite) { Set-Content $path $lines }
            else { Add-Content $path $lines }
            return
        } catch {
            Write-Host "  [.] write retry $($i+1): $($_.Exception.GetType().Name): $($_.Exception.Message)" -ForegroundColor DarkYellow
            if ($i -eq 4) { throw }
            Start-Sleep -Seconds 2
        }
    }
}

# Read an item's on-hand quantity. It's a METHOD - QuantityOnHand(asOf) -
# not a property (confirmed via type probe: StockItem/AssemblyItem both
# expose QuantityOnHand(DateTime) and QuantityAvailable(DateTime)).
function Get-ItemOnHand($company, [string]$itemId, $refCache) {
    $key = Resolve-Ref $company.Factories.InventoryItemFactory $itemId $refCache.Item
    $item = $company.Factories.InventoryItemFactory.Load($key)
    try { return [decimal]$item.QuantityOnHand((Get-Date)) } catch { }
    try { return [decimal]$item.QuantityAvailable((Get-Date)) } catch { }
    return $null
}

# The item's Sage (Ratech) description, cached per sweep - used instead
# of the customer's wording on sales order lines.
function Get-ItemDescription($company, [string]$itemId, $refCache) {
    $id = $itemId.Trim().ToUpper()
    if ($refCache.Desc.ContainsKey($id)) { return $refCache.Desc[$id] }
    $d = $null
    try {
        $key = Resolve-Ref $company.Factories.InventoryItemFactory $itemId $refCache.Item
        $item = $company.Factories.InventoryItemFactory.Load($key)
        $d = "$($item.Description)".Trim()
    } catch { }
    $refCache.Desc[$id] = $d
    return $d
}

# Push every item's ID -> description into the `items` table so the app
# can substitute Ratech descriptions at order-build time. Runs once per
# bridge process; a missing table (pre-migration) just logs and skips.
function Sync-ItemDescriptions($company) {
    if ($script:descSynced) { return }
    $script:descSynced = $true
    try {
        $il = $company.Factories.InventoryItemFactory.List()
        $il.Load()
        $rows = @()
        foreach ($it in $il) {
            $iid = "$($it.ID)".Trim()
            if ($iid) { $rows += @{ item_id = $iid; description = "$($it.Description)".Trim() } }
        }
        $h = Headers; $h['Prefer'] = 'resolution=merge-duplicates'
        for ($i = 0; $i -lt $rows.Count; $i += 400) {
            $batch = @($rows | Select-Object -Skip $i -First 400)
            Invoke-RestMethod -Uri "$SUPABASE_URL/rest/v1/items" -Method Post `
                -Headers $h -ContentType 'application/json' `
                -Body (ConvertTo-Json -InputObject $batch -Compress) -TimeoutSec 30 | Out-Null
        }
        Write-Host "  [.] item descriptions synced ($($rows.Count))" -ForegroundColor DarkGray
    } catch {
        Write-Host "  [!] item description sync skipped: $_" -ForegroundColor Yellow
    }
}

# Flip a packing row's status (e.g. back to 'open' when a build/invoice
# is blocked, or 'complete' once the invoice posts).
function Set-OrderStatus($orderKey, [string]$status) {
    # Never downgrade: a stock hold/failed job must not turn 'partial' back
    # into 'open' - that erases the shipped-round marker, and open rows are
    # the ones Close-MissingOrders can wrongly complete on a SO-list hiccup
    # (SO 57531, 2026-12-28). The filter makes the patch a no-op instead.
    $filter = "order_key=eq.$orderKey"
    if ($status -eq 'open') { $filter += '&status=not.in.(partial,complete)' }
    $body = @{ status = $status; updated_at = 'now()' } | ConvertTo-Json
    Invoke-RestMethod -Uri "$SUPABASE_URL/rest/v1/open_orders`?$filter" `
        -Method Patch -Headers (Headers) -Body $body -TimeoutSec 20 | Out-Null
}

# Write/clear a stock warning on an open_orders line so the app can
# show it next to the packed quantity.
# Roll a skipped/held build's qty back out of built_qty so re-saving the
# packed qty produces a build delta again (built_qty tracks "queued", and
# a skipped build queued nothing in Sage).
function Restore-BuiltQty($orderKey, $lines) {
    $uri = "$SUPABASE_URL/rest/v1/open_orders`?order_key=eq.$orderKey&select=lines"
    $row = (Invoke-RestMethod -Uri $uri -Headers (Headers) -TimeoutSec 20) | Select-Object -First 1
    if (-not $row) { return }
    foreach ($pl in $lines) {
        $want = "$($pl.item_id)".Trim().ToUpper()
        foreach ($l in $row.lines) {
            if ("$($l.item_id)".Trim().ToUpper() -eq $want) {
                $l.built_qty = [Math]::Max(0, [decimal]$l.built_qty - [decimal]$pl.qty)
            }
        }
    }
    $body = @{ lines = @($row.lines); updated_at = 'now()' } | ConvertTo-Json -Depth 8 -Compress
    Invoke-RestMethod -Uri "$SUPABASE_URL/rest/v1/open_orders`?order_key=eq.$orderKey" `
        -Method Patch -Headers (Headers) -Body $body -TimeoutSec 20 | Out-Null
}

function Set-LineWarning($orderKey, [string]$itemId, [string]$msg, $components = $null) {
    $uri = "$SUPABASE_URL/rest/v1/open_orders`?order_key=eq.$orderKey&select=lines"
    $row = (Invoke-RestMethod -Uri $uri -Headers (Headers) -TimeoutSec 20) | Select-Object -First 1
    if (-not $row) { return }
    $changed = $false
    foreach ($l in $row.lines) {
        if ("$($l.item_id)".Trim().ToUpper() -eq $itemId.Trim().ToUpper()) {
            if ($msg) {
                $l | Add-Member -NotePropertyName stock_warning -NotePropertyValue $msg -Force
                if ($components) {
                    $compArr = @($components | ForEach-Object {
                        @{ item = "$($_.item)"; need = [double]$_.need; have = [double]$_.have }
                    })
                    $l | Add-Member -NotePropertyName stock_components -NotePropertyValue $compArr -Force
                }
            } else {
                if ($l.PSObject.Properties['stock_warning']) { $l.PSObject.Properties.Remove('stock_warning') }
                if ($l.PSObject.Properties['stock_components']) { $l.PSObject.Properties.Remove('stock_components') }
                if ($l.PSObject.Properties['adjust_note']) { $l.PSObject.Properties.Remove('adjust_note') }
            }
            $changed = $true
        }
    }
    if ($changed) {
        $body = @{ lines = @($row.lines) } | ConvertTo-Json -Depth 8 -Compress
        Invoke-RestMethod -Uri "$SUPABASE_URL/rest/v1/open_orders`?order_key=eq.$orderKey" `
            -Method Patch -Headers (Headers) -Body $body -TimeoutSec 20 | Out-Null
    }
}

# Lazily-loaded set of assembly item IDs (per sweep).
$script:asmIds = $null
function Get-AssemblyIds($company) {
    if (-not $script:asmIds) {
        $script:asmIds = @{}
        $al = $company.Factories.AssemblyItemFactory.List()
        $al.Load()
        $al | ForEach-Object { $script:asmIds["$($_.ID)".Trim().ToUpper()] = $true }
    }
    return $script:asmIds
}

# Check packed ASSEMBLY lines against the item's on-hand. If a build hasn't
# posted yet (import still running, or skipped for components) the assembly
# item won't cover the shipped qty - the caller holds the invoice for the
# next sweep instead of letting Sage drive it negative.
function Test-InvoiceStock($company, $payload, $refCache) {
    $asm = Get-AssemblyIds $company
    $short = @()
    foreach ($l in $payload.lines) {
        $id = "$($l.item_id)".Trim().ToUpper()
        if (-not $asm.ContainsKey($id)) { continue }
        $need = [decimal]$l.quantity
        if ($need -le 0) { continue }
        try { $onh = Get-ItemOnHand $company $id $refCache } catch { $onh = $null }
        if ($null -ne $onh -and $onh -lt $need) {
            $short += @{ item = $id; need = $need; have = $onh }
        }
    }
    return $short
}

# Check BOM components against on-hand stock BEFORE writing build rows.
# Returns @{line; item; need; have} objects - 'line' is the packed assembly
# item so the app can attach the right components to the right line.
function Test-AssemblyStock($company, $lines, $bom, $refCache) {
    $short = @()
    foreach ($l in $lines) {
        $aid = "$($l.item_id)".Trim().ToUpper()
        $comps = if ($bom) { $bom[$aid] } else { $null }
        if (-not $comps -or [decimal]$l.qty -le 0) { continue }
        foreach ($c in $comps.GetEnumerator()) {
            $need = $c.Value * [decimal]$l.qty
            try { $onh = Get-ItemOnHand $company $c.Key $refCache } catch { $onh = $null }
            if ($null -ne $onh -and $onh -lt $need) {
                $short += @{ line = $aid; item = "$($c.Key)"; need = $need; have = $onh }
            }
        }
    }
    return $short
}

function Write-AssemblyBuild($lines, $bom, $parentKey = '') {
    # ASM_BUILDS_CSV in .env can relocate the staging file (e.g. off the
    # Desktop if a security product keeps blocking writes there).
    $csv = if ($env:ASM_BUILDS_CSV) { $env:ASM_BUILDS_CSV } else { Join-Path $PSScriptRoot 'assembly_builds.csv' }
    $header = 'Assembly Item ID,Reference,Date,Reason to Build,Quantity Built,Number of distributions,Quantity,Component Item ID,Revision Number Used'
    if (-not (Test-Path $csv)) { Write-WithRetry $csv $header -Overwrite }
    $rows = @()
    $missing = @()
    foreach ($l in $lines) {
        $aid = "$($l.item_id)".Trim().ToUpper()
        $qty = [decimal]$l.qty
        $comps = if ($bom) { $bom[$aid] } else { $null }
        if (-not $comps -or $qty -le 0) { $missing += $aid; continue }
        $rev = "$($bom["${aid}_rev"])"
        $ref = if ($parentKey) { 'SOB-' + $parentKey.Substring(0, [Math]::Min(8, $parentKey.Length)) } else { 'SO-BUILD' }
        foreach ($c in $comps.GetEnumerator()) {
            $cq = $c.Value * $qty
            $rows += "$aid,$ref,$(Get-Date -Format 'M/d/yyyy'),Packed SO build,$qty,$($comps.Count),$cq,$($c.Key),$rev"
        }
    }
    if ($rows) { Write-WithRetry $csv $rows }
    if ($missing) { return "no BOM for: $($missing -join ', ') - build manually" }
    return $null
}

# itemlist.csv = Sage "Item List" export (File > Select Import/Export >
# Inventory Items > Item List > Export) - supplies each item's last unit
# cost so adjustment rows can carry an explicit Amount. Sage posts blank
# amounts as 0, so a stale/missing export under-values the adjustment.
# Returns @{ itemId -> unitCost } or $null.
function Get-CostMap {
    $p = Join-Path $PSScriptRoot 'itemlist.csv'
    if (-not (Test-Path $p)) { return $null }
    $map = @{}
    $first = Get-Content $p -TotalCount 1
    if ($first -match 'item') {
        # Headed export - find the cost column by name.
        $col = (Import-Csv $p | Select-Object -First 1).PSObject.Properties.Name |
               Where-Object { $_ -match 'unit.?cost|item.?cost|last.?cost' } |
               Select-Object -First 1
        if (-not $col) { return $null }
        Import-Csv $p | ForEach-Object {
            $id = "$($_.'Item ID')".Trim().ToUpper()
            $raw = "$($_."$col")" -replace '[^\d.\-]', ''
            if ($id -and $raw -ne '') { $map[$id] = [decimal]$raw }
        }
    } else {
        # Headerless 2-column export: Item ID, Unit Cost
        Import-Csv $p -Header 'ItemID','UnitCost' | ForEach-Object {
            $id = "$($_.ItemID)".Trim().ToUpper()
            $raw = "$($_.UnitCost)" -replace '[^\d.\-]', ''
            if ($id -and $raw -ne '') { $map[$id] = [decimal]$raw }
        }
    }
    return $map
}

# Queue +/- on-hand adjustments for the Inventory Adjustments Journal import.
# Field order must match the Sage template's checked fields exactly.
function Write-InventoryAdjust($lines, $costs) {
    # INV_ADJ_CSV in .env can relocate the staging file.
    $csv = if ($env:INV_ADJ_CSV) { $env:INV_ADJ_CSV } else { Join-Path $PSScriptRoot 'inventory_adjustments.csv' }
    # Required Sage fields: Number of Distributions (always 1), GL Acct-Source
    # (INV_ADJ_GL_ACCT in .env) and Amount. Unit Cost is ignored on import.
    # Amount is normally left blank - Sage calculates it from the item's
    # cost; if a unit_cost is ever passed in the payload we emit
    # -(qty*cost), the sign Sage expects for the source-account credit.
    $glAcct = "$($env:INV_ADJ_GL_ACCT)"
    $header = 'Item ID,Reference,Date,GL Acct-Source,Quantity,Unit Cost,Reason to Adjust,Number of Distributions,Amount'
    if (-not (Test-Path $csv) -or (Get-Content $csv -TotalCount 1) -ne $header) {
        $rest = if (Test-Path $csv) { Get-Content $csv | Select-Object -Skip 1 } else { @() }
        Write-WithRetry $csv (@($header) + @($rest)) -Overwrite
    }
    $rows = @()
    $missing = @()
    foreach ($l in $lines) {
        $qty = [decimal]$l.qty
        if ($qty -eq 0) { continue }
        $reason = ("$($l.reason)" -replace ',', ';')
        $iid = "$($l.item_id)".Trim().ToUpper()
        $ucost = if ($l.unit_cost) { [decimal]$l.unit_cost }
                 elseif ($costs -and $costs.ContainsKey($iid)) { $costs[$iid] }
                 else { $null }
        if ($null -eq $ucost) { $missing += $iid }
        $amt = if ($null -ne $ucost) { -($qty * $ucost) } else { '' }
        $rows += "$($l.item_id),ADJ,$(Get-Date -Format 'M/d/yyyy'),$glAcct,$qty,$ucost,$reason,1,$amt"
    }
    if ($rows) { Write-WithRetry $csv $rows }
    if ($missing) { return "no unit cost for $($missing -join ', ') - re-export itemlist.csv; Amount left blank" }
    return $null
}

# Delete a sales order in Sage (app-side delete button queues this).
# Returns a warning string or $null.
# Sales-order list is 40k+ rows - load once per sweep, lazily.
# Callers that create or delete an SO must set $script:soList = $null
# afterwards so the cache doesn't serve stale data to later jobs.
$script:soList = $null

# Line references stringify as EntityReference<...>:Key(N) - not the item ID.
# Keep the loaded item list and resolve each line's reference via GetItemByKey.
$script:itemList = $null
function Get-ItemKeyMap($company) {
    if ($null -eq $script:itemList) {
        Write-Host "  [.] loading item list..." -ForegroundColor DarkGray
        $script:itemList = $company.Factories.InventoryItemFactory.List()
        $script:itemList.Load()
        Write-Host "  [.] item list loaded ($($script:itemList.Count))" -ForegroundColor DarkGray
    }
    return $script:itemList
}

function Get-LineItemId($line, $company, $list) {
    try { $iid = "$($line.InventoryItemReference.Key.ID)"; if ($iid) { return $iid } } catch { }
    try { $iid = "$($line.InventoryItemReference.ID)";     if ($iid) { return $iid } } catch { }
    try {
        $item = $company.Factories.InventoryItemFactory.Load($line.InventoryItemReference)
        if ($item -and $item.ID) { return "$($item.ID)" }
    } catch { }
    try {
        $hit = $list.GetItemByKey($line.InventoryItemReference)
        if ($hit) { return "$($hit.ID)" }
    } catch { }
    return "$($line.InventoryItemReference)"
}

function Get-SoList($company) {
    if ($null -eq $script:soList) {
        Write-Host "  [.] loading SO list..." -ForegroundColor DarkGray
        $script:soList = $company.Factories.SalesOrderFactory.List()
        try {
            # only open SOs: closed/invoiced ones read as "missing", which is
            # what every consumer (delete/update/invoice/close-missing) wants
            $fe   = [Sage.Peachtree.API.Collections.Generic.FilterExpression]
            $flt  = $fe::Equal($fe::Property('SalesOrder.IsClosed'), $fe::Constant([bool]$false))
            $mods = [Sage.Peachtree.API.Collections.Generic.LoadModifiers]::Create()
            $mods.Filters = $flt
            $script:soList.Load($mods)
            Write-Host "  [.] SO list loaded ($($script:soList.Count) open)" -ForegroundColor DarkGray
        } catch {
            Write-Host "  [!] filtered load failed ($_); loading all" -ForegroundColor Yellow
            $script:soList = $company.Factories.SalesOrderFactory.List()
            $script:soList.Load()
            Write-Host "  [.] SO list loaded ($($script:soList.Count))" -ForegroundColor DarkGray
        }
    }
    return $script:soList
}

function Remove-SalesOrder($company, [string]$soNo) {
    $hit = (Get-SoList $company) | Where-Object { "$($_.ReferenceNumber)" -eq $soNo } | Select-Object -First 1
    if (-not $hit) { return "SO $soNo not in Sage (already deleted or invoiced)" }
    $so = $company.Factories.SalesOrderFactory.Load($hit.Key)
    if (-not $so.IsDeleteAllowed) { throw "Sales order $soNo cannot be deleted" }
    $so.Delete()
    $script:soList = $null   # list changed - force reload
    return $null
}

# Auto-close packing rows whose SO disappeared from Sage (deleted or invoiced).
function Close-MissingOrders($company) {
    $uri = "$SUPABASE_URL/rest/v1/open_orders`?status=in.(open,short)&sage_order_no=not.is.null&select=order_key,sage_order_no"
    $rows = Get-RowsClean $uri
    if (-not $rows.Count) { return }
    $existing = @{}
    (Get-SoList $company) | ForEach-Object { $existing["$($_.ReferenceNumber)"] = $true }
    if ($existing.Count -eq 0) { Write-Host "  [!] missing-order check: SO list empty - skipping (would mass-close)" -ForegroundColor Yellow; return }
    foreach ($r in $rows) {
        if (-not $existing.ContainsKey("$($r.sage_order_no)")) {
            $body = @{ status = 'complete'; updated_at = 'now()' } | ConvertTo-Json
            Invoke-RestMethod -Uri "$SUPABASE_URL/rest/v1/open_orders`?order_key=eq.$($r.order_key)" `
                -Method Patch -Headers (Headers) -Body $body -TimeoutSec 20 | Out-Null
            Write-Host "[~] open order closed - SO $($r.sage_order_no) no longer in Sage" -ForegroundColor DarkYellow
        }
    }
}

# Sync per-line shipped quantities from Sage into open_orders, and complete
# rows whose SO has closed. Multi-invoice backorder lifecycle: partial
# invoices leave the SO open with QuantityShipped < Quantity per line; the
# row stays open in the app until Sage closes the order. SmartPosting posts
# invoices asynchronously, so this runs every sweep and converges whenever
# posting catches up - never trust the just-saved invoice's state.
# REST reads inside a Sage COM session can silently come back empty even
# when the HTTP response is fine (seen 2026-12-28: 200 + full body, zero
# parsed rows). The fetch below runs in a fresh 32-bit process so the JSON
# parse happens in a clean domain; fall back to Get-Rows if missing.
function Get-RowsClean($uri) {
    $helper = Join-Path $PSScriptRoot 'fetch_rows.ps1'
    if (Test-Path $helper) {
        $out = [IO.Path]::GetTempFileName()
        try {
            & "$env:WINDIR\SysWOW64\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass `
                -File $helper -Uri $uri -Key $SUPABASE_KEY -Out $out | Out-Null
            $json = Get-Content $out -Raw -ErrorAction SilentlyContinue
            if ($json -and $json.TrimStart().StartsWith('ERR:')) {
                Write-Host "  [!] clean fetch failed: $($json.Trim().Substring(0, [Math]::Min(200, $json.Trim().Length)))" -ForegroundColor Yellow
                return @()
            }
            if ($null -eq $json) { return @() }
            $parsed = $json | ConvertFrom-Json
            if ($null -ne $parsed -and $parsed.PSObject.Properties.Name -contains 'value' -and $parsed.PSObject.Properties.Name -contains 'Count') {
                return @($parsed.value)
            }
            return @($parsed)
        } finally { Remove-Item $out -Force -ErrorAction SilentlyContinue }
    }
    return Get-Rows $uri
}

function Sync-ShippedQuantities($company) {
    $uri = "$SUPABASE_URL/rest/v1/open_orders`?status=in.(open,short,partial)&sage_order_no=not.is.null&select=order_key,sage_order_no,lines,status"
    $rows = @(Get-RowsClean $uri)
    Write-Host "  [.] shipped-sync: $($rows.Count) open row(s)" -ForegroundColor DarkGray
    if (-not $rows.Count) { return }
    $map = Get-ItemKeyMap $company
    foreach ($r in $rows) {
        $soNo = "$($r.sage_order_no)"
        $hit = (Get-SoList $company) | Where-Object { "$($_.ReferenceNumber)" -eq $soNo } | Select-Object -First 1
        if (-not $hit) { Write-Host "  [.] shipped-sync: SO $soNo not in list - skip" -ForegroundColor DarkGray; continue }
        try {
            $so = $company.Factories.SalesOrderFactory.Load($hit.Key)
            Write-Host "  [.] shipsync: SO $soNo loaded - $($so.SalesOrderLines.Count) line(s) IsClosed=$($so.IsClosed)" -ForegroundColor DarkGray
        } catch { Write-Host "  [!] shipped-sync: SO $soNo load failed: $_" -ForegroundColor Yellow; continue }
        # per-item shipped totals off the SO lines (item can span lines - sum)
        $shippedByItem = @{}
        foreach ($ln in $so.SalesOrderLines) {
            $iid = (Get-LineItemId $ln $company $map).Trim().ToUpper()
            if (-not $iid) { continue }
            if (-not $shippedByItem.ContainsKey($iid)) { $shippedByItem[$iid] = [decimal]0 }
            try { $shippedByItem[$iid] += [decimal]$ln.QuantityShipped } catch { }
        }
        $lines = $r.lines
        if (-not $lines) { continue }
        $dirty = $false
        foreach ($l in $lines) {
            $lid = "$($l.item_id)".Trim().ToUpper()
            $tot = $null
            foreach ($k in $shippedByItem.Keys) {
                if ($lid -match [regex]::Escape($k) -or $k -match [regex]::Escape($lid)) {
                    $tot = $shippedByItem[$k]
                }
            }
            if ($null -ne $tot) {
                $cur = 0
                try { $cur = [decimal]($l.qty_shipped) } catch { $cur = 0 }
                if ($cur -ne $tot -or -not ($l.PSObject.Properties.Name -contains 'qty_shipped')) {
                    # double, not raw decimal - Sage decimals serialize with a
                    # 19-digit fraction tail in ConvertTo-Json
                    $l | Add-Member -NotePropertyName qty_shipped -NotePropertyValue ([double]$tot) -Force
                    # qty_packed is the in-flight (queued, unconfirmed) qty in
                    # the ship-now model: shipments landing in Sage confirm it,
                    # so decrement by whatever this line's shipped qty rose.
                    $increase = [double]($tot - $cur)
                    if ($increase -gt 0) {
                        $pk = 0.0
                        try { $pk = [double]($l.qty_packed) } catch { $pk = 0.0 }
                        if ($pk -gt 0) {
                            $newPk = [math]::Max(0.0, $pk - $increase)
                            $l | Add-Member -NotePropertyName qty_packed -NotePropertyValue $newPk -Force
                        }
                    }
                    $dirty = $true
                }
            }
        }
        $closed = $false
        try { $closed = [bool]$so.IsClosed } catch { }
        $newStatus = $null
        if ($closed -and "$($r.status)" -ne 'complete') { $newStatus = 'complete' }
        elseif (-not $closed -and "$($r.status)" -eq 'open') {
            # anything shipped at all -> visually partial
            $anyShipped = $false
            foreach ($l in $lines) { try { if ([decimal]($l.qty_shipped) -gt 0) { $anyShipped = $true } } catch { } }
            if ($anyShipped) { $newStatus = 'partial' }
        }
        if ($dirty -or $newStatus) {
            Write-Host "  [.] shipped-sync: SO $soNo dirty=$dirty newStatus=$newStatus items=$(($shippedByItem.Keys | Sort-Object) -join ',')" -ForegroundColor DarkGray
            $body = @{ lines = $lines; updated_at = 'now()' }
            if ($newStatus) { $body['status'] = $newStatus }
            $json = $body | ConvertTo-Json -Depth 6
            try {
                Invoke-RestMethod -Uri "$SUPABASE_URL/rest/v1/open_orders`?order_key=eq.$($r.order_key)" `
                    -Method Patch -Headers (Headers) -Body $json -TimeoutSec 20 | Out-Null
                if ($newStatus -eq 'complete') {
                    Write-Host "[~] $($r.order_key.Substring(0,8)) complete - SO $soNo closed in Sage" -ForegroundColor DarkYellow
                }
            } catch { Write-Host "  [!] shipped-sync patch failed: $_" -ForegroundColor Yellow }
        }
    }
}

# Create a sales invoice from a sales order using the packed (shipped)
# quantities. AddSalesOrderLine() links each invoice line back to its SO
# line - Sage ships that quantity and closes the SO when fully shipped.
# $freight/$freightService come from a carrier quote selected in the app.
function New-SalesInvoice($company, [string]$soNo, $packLines, $freight, $freightService) {
    $hit = (Get-SoList $company) | Where-Object { "$($_.ReferenceNumber)" -eq $soNo } | Select-Object -First 1
    if (-not $hit) { throw "Sales order '$soNo' not found (already invoiced or deleted)" }
    $so = $company.Factories.SalesOrderFactory.Load($hit.Key)

    $inv = $company.Factories.SalesInvoiceFactory.Create()
    $inv.CustomerReference = $so.CustomerReference
    $inv.CustomerPurchaseOrderNumber = $so.CustomerPurchaseOrderNumber
    $inv.Date = Get-Date
    try { $inv.ShipDate = Get-Date } catch { }
    if ($so.ShipVia) { $inv.ShipVia = $so.ShipVia }
    try { $inv.TermsDescription = $so.TermsDescription } catch { }
    if ($freightService) { try { $inv.ShipVia = "$freightService" } catch { } }
    try { $inv.FreightAmount = if ($null -ne $freight) { [decimal]$freight } else { 0 } } catch { }
    try { $inv.SalesTaxCodeReference = $so.SalesTaxCodeReference } catch { }
    try {
        $inv.ShipToAddress.Name = $so.ShipToAddress.Name
        $inv.ShipToAddress.Address.Address1 = $so.ShipToAddress.Address.Address1
        $inv.ShipToAddress.Address.Address2 = $so.ShipToAddress.Address.Address2
        $inv.ShipToAddress.Address.City = $so.ShipToAddress.Address.City
        $inv.ShipToAddress.Address.State = $so.ShipToAddress.Address.State
        $inv.ShipToAddress.Address.Zip = $so.ShipToAddress.Address.Zip
        $inv.ShipToAddress.Address.Country = $so.ShipToAddress.Address.Country
    } catch { }

    # Aggregate packed qtys per item: the same item can appear on several SO
    # lines (two buyers in one consolidated batch ordering the same kit), and
    # a flat last-wins map mis-ships them when the line quantities differ.
    $wantSum = @{}
    foreach ($l in $packLines) {
        $k = "$($l.item_id)".Trim().ToUpper()
        if (-not $wantSum.ContainsKey($k)) { $wantSum[$k] = [decimal]0 }
        $wantSum[$k] += [decimal]$l.quantity
    }

    $shipped = 0
    $seen = @()
    $map = Get-ItemKeyMap $company
    foreach ($soLn in $so.SalesOrderLines) {
        $iid = Get-LineItemId $soLn $company $map
        $seen += $iid
        $qty = $null
        $hitKey = $null
        foreach ($k in $wantSum.Keys) {
            if ($iid.Trim().ToUpper() -match [regex]::Escape($k) -or $k -match [regex]::Escape($iid.Trim().ToUpper())) {
                $qty = $wantSum[$k]
                $hitKey = $k
            }
        }
        if ($null -eq $qty -or $qty -le 0) { continue }
        # Distribute the item's remaining packed qty across its SO lines in
        # order. Cap by the line's REMAINING quantity (ordered - already
        # shipped): multi-invoice backorder rounds must never re-ship what
        # earlier invoices already shipped.
        $shipQty = [decimal]$qty
        try {
            $remaining = [decimal]$soLn.Quantity
            try { $remaining -= [decimal]$soLn.QuantityShipped } catch { }
            if ($shipQty -gt $remaining) { $shipQty = $remaining }
        } catch { }
        if ($shipQty -le 0) { continue }
        $wantSum[$hitKey] = $qty - $shipQty
        $invLn = $inv.AddSalesOrderLine($soLn)
        $invLn.Quantity = [decimal]$shipQty
        $invLn.Amount = [math]::Round([decimal]$shipQty * [decimal]$invLn.UnitPrice, 2)
        $shipped++
    }
    if (-not $shipped) { throw "No invoice lines matched the packed items (SO lines: $($seen -join ', '); wanted: $($wantSum.Keys -join ', '))" }
    # Auto-number the invoice. The method name varies between API builds,
    # so try the known name then reflection-scan for anything like
    # *Invoice*Number* on the ReferenceNumber service.
    $invNo = $null
    $refSvc = $company.Services.ReferenceNumber
    if ($refSvc) {
        try { $invNo = "$($refSvc.TakeNextInvoiceNumber())" } catch { }
        if (-not $invNo) {
            $t = $refSvc.GetType()
            $m = $t.GetMethods() | Where-Object {
                $_.Name -match 'Invoice' -and $_.GetParameters().Count -eq 0 `
                    -and -not $_.IsSpecialName
            } | Select-Object -First 1
            if ($m) { try { $invNo = "$($m.Invoke($refSvc, @()))" } catch { } }
            if (-not $invNo) {
                $p = $t.GetProperties() | Where-Object { $_.Name -match 'Invoice' } | Select-Object -First 1
                if ($p) { try { $invNo = "$($p.GetValue($refSvc))" } catch { } }
            }
        }
    }
    if ($invNo -and $invNo.Trim()) {
        try { $inv.ReferenceNumber = $invNo.Trim() } catch { }
    } else {
        Write-Host "  [!] no next-invoice-number method found - invoice may save without a number"
    }
    $inv.Save()
    $script:soList = $null   # SO may have closed - invalidate the list
    $refNo = "$($inv.ReferenceNumber)"
    if (-not $refNo) {
        try { $refNo = "$($company.Factories.SalesInvoiceFactory.Load($inv.Key).ReferenceNumber)" } catch { }
    }
    return $refNo
}

function Update-SalesOrder($company, [string]$soNo, $lines) {
    $hit = (Get-SoList $company) | Where-Object { "$($_.ReferenceNumber)" -eq $soNo } | Select-Object -First 1
    if (-not $hit) { throw "Sales order '$soNo' not found" }
    $so = $company.Factories.SalesOrderFactory.Load($hit.Key)
    # Probe-verified 2026-12-15/16 (qty_probe*.ps1 on the Sage PC):
    #  - Save() rejects qty/Amount disagreement, so changed lines need Amount recalculated
    #  - zero-qty lines can never save - MarkForDeletion is the only way (deletion itself
    #    works fine, proven on production SO 57425)
    #  - rewriting same-value quantities on UNCHANGED lines is what trips the
    #    "quantity needs to be calculated" validation - skip lines that aren't changing
    #  - materialize the line collection BEFORE mutating: MarkForDeletion during a live
    #    enumeration makes the iterator skip following lines
    #  - null quantity in the payload = blank packer cell = 0 per the app's fillna(0) logic
    $want = @{}
    foreach ($l in $lines) { $want["$($l.item_id)"] = $l.quantity }
    $seen = @()
    $matched = 0
    $changed = 0
    $map = Get-ItemKeyMap $company
    $todo = @()
    foreach ($ln in @($so.SalesOrderLines)) {
        $iid = Get-LineItemId $ln $company $map
        $seen += $iid
        foreach ($k in $want.Keys) {
            if ($iid -match [regex]::Escape($k) -or $k -match [regex]::Escape($iid)) {
                $qty = [decimal]0
                if ($null -ne $want[$k] -and "$($want[$k])" -ne '') { $qty = [decimal]$want[$k] }
                $matched++
                $cur = [decimal]$ln.Quantity
                if ($qty -eq $cur) {
                    Write-Host "  [qty] $soNo $iid already $qty - untouched"
                } else {
                    $todo += @{ line = $ln; item = $iid; qty = $qty }
                }
            }
        }
    }
    foreach ($t in $todo) {
        $ln = $t.line
        if ($t.qty -le 0) {
            $ln.MarkForDeletion() | Out-Null
            Write-Host "  [qty] $soNo $($t.item) -> 0 (line marked for deletion)"
        } else {
            $ln.Quantity = $t.qty
            $ln.Amount = $t.qty * [decimal]$ln.UnitPrice
            Write-Host "  [qty] $soNo $($t.item) -> $($t.qty)"
        }
        $changed++
    }
    if (-not $matched) { return "no SO lines matched (SO lines: $($seen -join ', '); wanted: $($want.Keys -join ', '))" }
    if ($changed) { $so.Save() }
    else { Write-Host "  [qty] $soNo nothing to change - skipping save" }
    return $null
}

Write-Host "Sage bridge v3 polling every $POLL_SECONDS s - Ctrl+C to stop"
$sess = $null
$idleSweeps = 0
$script:holdMsg = @{}
$script:lastShipSync = [datetime]::MinValue
$pauseFile = Join-Path $PSScriptRoot 'PAUSE'

# Quiet window (PAUSE_START/PAUSE_END in .env, HH:mm; optional PAUSE_DAYS as a
# comma-separated list like "Fri" or "Mon,Wed,Fri" - empty means every day):
# the bridge releases the Sage session inside the window so scheduled or
# manual backups never hit "company in use". Supports overnight windows.
$pwStart = if ($env:PAUSE_START) { try { [TimeSpan]::Parse($env:PAUSE_START) } catch { $null } } else { $null }
$pwEnd   = if ($env:PAUSE_END)   { try { [TimeSpan]::Parse($env:PAUSE_END) }   catch { $null } } else { $null }
$pwDays = @()
if ($env:PAUSE_DAYS) {
    foreach ($d in ($env:PAUSE_DAYS -split ',')) {
        $d = $d.Trim()
        foreach ($day in [Enum]::GetValues([DayOfWeek])) {
            if ($d.Length -ge 2 -and $day.ToString().StartsWith($d, [StringComparison]::OrdinalIgnoreCase)) {
                $pwDays += $day; break
            }
        }
    }
}
# PO lookup: return a Sage purchase order's lines so the app can fill a
# receiving table with Sage's own item IDs/qtys instead of trusting the
# vendor's printed part description on the bill of lading.
function Get-PurchaseOrderLines($company, [string]$poNo) {
    if ($null -eq $script:poList) {
        Write-Host "  [.] loading PO list..." -ForegroundColor DarkGray
        $script:poList = $company.Factories.PurchaseOrderFactory.List()
        $script:poList.Load()
        Write-Host "  [.] PO list loaded ($($script:poList.Count))" -ForegroundColor DarkGray
    }
    $hit = $script:poList | Where-Object { "$($_.ReferenceNumber)" -eq $poNo } | Select-Object -First 1
    if (-not $hit) { throw "Purchase order '$poNo' not found in Sage" }
    $po = $company.Factories.PurchaseOrderFactory.Load($hit.Key)
    $coll = $null
    foreach ($pn in 'PurchaseOrderLines','LineItems','Lines') {
        try { $cand = $po.$pn; if ($cand -and $cand.Count) { $coll = $cand; break } } catch { }
    }
    if (-not $coll) { throw "PO $poNo has no readable line items" }
    $vendor = ''
    try { $vendor = "$($company.Factories.VendorFactory.Load($po.VendorReference).Name)".Trim() } catch { }
    $lines = @()
    foreach ($l in $coll) {
        $iid = Get-LineItemId $l $company (Get-ItemKeyMap $company)
        $desc = ''
        try { $desc = "$($l.Description)".Trim() } catch { }
        $qty = 0
        try { $qty = [decimal]$l.Quantity } catch { }
        $lines += [pscustomobject]@{ item_id = $iid; description = $desc; qty = $qty }
    }
    $dt = ''
    try { $dt = $po.Date.ToString('M/d/yyyy') } catch { }
    return [pscustomobject]@{ po_number = $poNo; vendor = $vendor; date = $dt; lines = $lines }
}

# Overwrite a queue row's payload (the PO lookup response lives there).
function Set-JobPayload($key, $payload) {
    $body = @{ payload = $payload; updated_at = 'now()' } | ConvertTo-Json -Depth 8
    Invoke-RestMethod -Uri "$SUPABASE_URL/rest/v1/$TABLE`?order_key=eq.$key" `
        -Method Patch -Headers (Headers) -Body $body -TimeoutSec 20 | Out-Null
}

function Test-PauseWindow {
    if ($null -eq $script:pwStart -or $null -eq $script:pwEnd) { return $false }
    if ($script:pwDays.Count -gt 0 -and $script:pwDays -notcontains (Get-Date).DayOfWeek) { return $false }
    $now = (Get-Date).TimeOfDay
    if ($script:pwStart -le $script:pwEnd) {
        return $now -ge $script:pwStart -and $now -lt $script:pwEnd
    }
    return $now -ge $script:pwStart -or $now -lt $script:pwEnd  # overnight wrap
}
$script:pwStart = $pwStart; $script:pwEnd = $pwEnd; $script:pwDays = $pwDays

# Remote pause: the app's sidebar "Pause Sage bridge" switch sets
# bridge_control.paused in Supabase. Same effect as the PAUSE file, so the
# customer can free Sage for single-user tasks (bulk price changes) without
# touching this PC. Errors keep the last known value - a network blip
# shouldn't grab Sage back mid-task. Missing table = feature off.
$script:remotePause = $false
$script:ctlWarned = $false
function Get-RemotePause {
    try {
        $r = @(Get-Rows "$SUPABASE_URL/rest/v1/bridge_control?id=eq.1&select=paused")
        $script:remotePause = [bool]($r.Count -and $r[0].paused -eq $true)
    } catch {
        if (-not $script:ctlWarned) {
            Write-Host "  [!] bridge_control unreadable (run supabase_setup.sql?): $_" -ForegroundColor Yellow
            $script:ctlWarned = $true
        }
    }
    return $script:remotePause
}

# Report state back so the app can show when Sage is actually free.
# Writes on change, else a heartbeat once a minute.
$script:lastState = ''
$script:lastStateAt = [datetime]::MinValue
function Set-BridgeState([string]$state) {
    if ($state -eq $script:lastState -and ((Get-Date) - $script:lastStateAt).TotalSeconds -lt 60) { return }
    try {
        $h = Headers; $h['Prefer'] = 'resolution=merge-duplicates'
        $row = @{ id = 1; bridge_state = $state; bridge_seen_at = (Get-Date).ToUniversalTime().ToString('o') }
        Invoke-RestMethod -Uri "$SUPABASE_URL/rest/v1/bridge_control?on_conflict=id" -Method Post `
            -Headers $h -ContentType 'application/json' `
            -Body (ConvertTo-Json -InputObject @($row) -Compress) -TimeoutSec 10 | Out-Null
        $script:lastState = $state
        $script:lastStateAt = Get-Date
    } catch { }
}

while ($true) {
    # PAUSE flag file or quiet window: release the Sage company (backups,
    # maintenance) and idle until normal operation resumes.
    $remote = Get-RemotePause
    if ($remote -or (Test-Path $pauseFile) -or (Test-PauseWindow)) {
        if ($sess) {
            try { $sess.Session.End() } catch { }
            $sess = $null
            $why = if ($remote) { 'app switch' } else { 'PAUSE file / quiet window' }
            Write-Host "[|] PAUSED ($why) - Sage session released" -ForegroundColor DarkYellow
        }
        Set-BridgeState 'paused'
        Start-Sleep $POLL_SECONDS
        continue
    }
    # Keep the Sage session open across sweeps - the begin/request/open
    # handshake is the slow part. Reopen only after a failure.
    try {
        if (-not $sess) {
            $sess = Open-SageCompany
            Write-Host "  [.] sage open OK" -ForegroundColor DarkGray
            Sync-ItemDescriptions $sess.Company
        }
        Set-BridgeState 'running'
        $refCache = @{ Customer = @{}; Item = @{}; Account = @{}; Desc = @{} }
        $bom = Get-BomMap
        $costs = Get-CostMap
        $script:asmIds = $null
        $script:soList = $null   # fresh view per sweep - drop stale cached list
        $script:itemList = $null
        $pendingRows = @(Get-Pending)
        if ($pendingRows.Count) {
            Write-Host "[.] sweep $(Get-Date -Format 'HH:mm:ss') - pending rows: $($pendingRows.Count)" -ForegroundColor DarkGray
            $idleSweeps = 0
        } else {
            $idleSweeps++
            if ($idleSweeps % 40 -eq 1) { Write-Host "[.] idle heartbeat $(Get-Date -Format 'HH:mm:ss')" -ForegroundColor DarkGray }
        }
        foreach ($row in $pendingRows) {
            $key = $row.order_key
            Write-Host "  [.] claim $key ($($row.job_type))..." -ForegroundColor DarkGray
            if (-not (Claim-Order $key)) { Write-Host "  [.] claim skipped (0 rows updated)" -ForegroundColor DarkGray; continue }
            try {
                if ($row.job_type -eq 'qty_update') {
                    $warn = Update-SalesOrder $sess.Company "$($row.payload.sage_order_no)" $row.payload.lines
                    Finish-Order $key 'done' $null $warn
                    Write-Host "[+] $($key.Substring(0,8)) -> updated SO $($row.payload.sage_order_no) quantities"
                } elseif ($row.job_type -eq 'build_assembly') {
                    $short = Test-AssemblyStock $sess.Company $row.payload.lines $bom $refCache
                    if ($short) {
                        # Hold (not done): re-checks each sweep so the build
                        # fires as soon as the components post. A re-saved
                        # packed qty queues a newer job that supersedes this
                        # one, so a stale qty can't fire later.
                        $desc = ($short | ForEach-Object { "$($_.item): need $($_.need.ToString('0.##')), have $($_.have.ToString('0.##'))" }) -join '; '
                        $msg = "insufficient components - lower Packed qty or build in Sage: $desc"
                        Finish-Order $key 'pending' $null $msg
                        try { Restore-BuiltQty $row.payload.parent_order $row.payload.lines } catch { }
                        foreach ($l in $row.payload.lines) {
                            $lid = "$($l.item_id)".Trim().ToUpper()
                            $comps = @($short | Where-Object { $_.line -eq $lid })
                            Set-LineWarning $row.payload.parent_order "$($l.item_id)" $msg $comps
                        }
                        try { Set-OrderStatus $row.payload.parent_order 'open' } catch { }
                        if ($script:holdMsg[$key] -ne $desc) {
                            $script:holdMsg[$key] = $desc
                            Write-Host "[~] $($key.Substring(0,8)) held - $desc" -ForegroundColor DarkYellow
                        }
                    } else {
                        $warn = Write-AssemblyBuild $row.payload.lines $bom "$($row.payload.parent_order)"
                        Finish-Order $key 'done' $null $warn
                        foreach ($l in $row.payload.lines) {
                            Set-LineWarning $row.payload.parent_order "$($l.item_id)" $null
                        }
                        $script:asmNeedsImport = $true
                        Write-Host "[+] $($key.Substring(0,8)) -> assembly build row(s) added to assembly_builds.csv$(if($warn){" ($warn)"})"
                    }
                } elseif ($row.job_type -eq 'create_invoice') {
                    $short = Test-InvoiceStock $sess.Company $row.payload $refCache
                    if ($short) {
                        # build not posted yet (or skipped) - hold for next sweep
                        $desc = ($short | ForEach-Object { "$($_.item): need $($_.need.ToString('0.##')), on-hand $($_.have.ToString('0.##'))" }) -join '; '
                        Finish-Order $key 'pending' $null "waiting on assembly stock: $desc"
                        try { Set-OrderStatus $row.payload.parent_order 'open' } catch { }
                        # Attach component-level shortfalls so the app can show
                        # inline adjust controls next to the warning.
                        $adjLines = @($row.payload.lines | ForEach-Object {
                            [pscustomobject]@{ item_id = "$($_.item_id)"; qty = [decimal]$_.quantity }
                        })
                        $compShort = @(Test-AssemblyStock $sess.Company $adjLines $bom $refCache)
                        foreach ($s in $short) {
                            # Only components are adjustable here - the
                            # assembly's own stock comes from the build job.
                            $comps = @($compShort | Where-Object { $_.line -eq $s.item })
                            Set-LineWarning $row.payload.parent_order $s.item "waiting on assembly stock: $desc" $comps
                        }
                        if ($script:holdMsg[$key] -ne $desc) {
                            $script:holdMsg[$key] = $desc
                            Write-Host "[~] $($key.Substring(0,8)) held - $desc" -ForegroundColor DarkYellow
                        }
                    } else {
                        $invNo = New-SalesInvoice $sess.Company "$($row.payload.sage_order_no)" $row.payload.lines $row.payload.freight $row.payload.freight_service
                        Finish-Order $key 'done' $invNo
                        # Completion is NOT marked here: partial invoices leave
                        # the SO open for backorder rounds. Sync-ShippedQuantities
                        # flips the row to complete when Sage closes the order
                        # (SmartPosting posts asynchronously - the close lags).
                        Write-Host "[+] $($key.Substring(0,8)) -> Sage invoice $invNo (from SO $($row.payload.sage_order_no))"
                    }
                } elseif ($row.job_type -eq 'adjust_inventory') {
                    # Guard: a negative delta can't remove more than on-hand.
                    $short = @()
                    foreach ($l in $row.payload.lines) {
                        $need = -[decimal]$l.qty
                        if ($need -le 0) { continue }
                        try { $onh = Get-ItemOnHand $sess.Company "$($l.item_id)" $refCache } catch { $onh = $null }
                        if ($null -ne $onh -and $onh -lt $need) { $short += "$($l.item_id): removing $need, on-hand $onh" }
                    }
                    if ($short) { throw "insufficient on-hand: $($short -join '; ')" }
                    # Refresh last-unit-cost from Sage's Item List export so
                    # adjustment Amounts use current cost - but skip the ~60s
                    # UI drive when the file was refreshed recently.
                    $exp = Join-Path $PSScriptRoot 'export_itemlist.ps1'
                    $ilst = Join-Path $PSScriptRoot 'itemlist.csv'
                    $stale = -not (Test-Path $ilst) -or
                             ((Get-Date) - (Get-Item $ilst).LastWriteTime).TotalMinutes -gt 15
                    if ($stale -and (Test-Path $exp)) {
                        try {
                            Write-Host "  [.] refreshing item costs (itemlist export)..." -ForegroundColor DarkGray
                            & $exp
                            $costs = Get-CostMap
                        } catch { Write-Host "  [!] itemlist export failed - using existing file: $_" -ForegroundColor Yellow }
                    }
                    $adjWarn = Write-InventoryAdjust $row.payload.lines $costs
                    Finish-Order $key 'done' $null $adjWarn
                    $script:adjNeedsImport = $true
                    Write-Host "[+] $($key.Substring(0,8)) -> inventory adjustment row(s) queued$(if($adjWarn){" ($adjWarn)"})"
                } elseif ($row.job_type -eq 'po_lookup') {
                    $res = Get-PurchaseOrderLines $sess.Company "$($row.payload.po_number)"
                    Set-JobPayload $key $res
                    Finish-Order $key 'done'
                    Write-Host "[+] $($key.Substring(0,8)) -> PO $($res.po_number) lookup ($($res.lines.Count) line(s))"
                } elseif ($row.job_type -eq 'void_order') {
                    $warn = Remove-SalesOrder $sess.Company "$($row.payload.sage_order_no)"
                    Finish-Order $key 'done' $null $warn
                    Write-Host "[+] $($key.Substring(0,8)) -> deleted Sage SO $($row.payload.sage_order_no)$(if($warn){" ($warn)"})"
                } elseif ($row.job_type -eq 'extract_full') {
                    $script:extractNext = ''
                    $res = Invoke-Extraction $sess.Company $row.payload
                    Finish-Order $key 'done' $null $res
                    Write-Host "[+] extraction: $res"
                    if ($script:extractNext) { Enqueue-ExtractNext $script:extractNext }
                } else {
                    $soNo = New-SalesOrder $sess.Company $row.payload $refCache
                    Finish-Order $key 'done' $soNo
                    Record-SoNumber "$($row.payload.order_key)" $soNo
                    if (-not $script:asmIds) {
                        $script:asmIds = @{}
                        $al = $sess.Company.Factories.AssemblyItemFactory.List()
                        $al.Load()
                        $al | ForEach-Object { $script:asmIds["$($_.ID)".Trim().ToUpper()] = $true }
                    }
                    try {
                        Set-AssemblyFlags "$($row.payload.order_key)" $script:asmIds
                    } catch { Write-Host "  [!] assembly flag failed: $_" -ForegroundColor Yellow }
                    Write-Host "[+] $($key.Substring(0,8)) -> Sage sales order $soNo"
                }
            } catch {
                Finish-Order $key 'error' $null "$_"
                Write-Host "[!] $($key.Substring(0,8)) FAILED: $_" -ForegroundColor Red
                # Failed job on a known packing order - put it back in the list
                if ($row.payload.parent_order) {
                    try { Set-OrderStatus $row.payload.parent_order 'open' } catch { }
                }
            }
        }
        try { Close-MissingOrders $sess.Company } catch {
            Write-Host "  [!] missing-order check failed: $_" -ForegroundColor Yellow
        }
        # Throttled: a full SO load per open order every 30s sweep would
        # hammer the COM session. 5-minute cadence is plenty - backorder
        # rounds are hours apart and SmartPosting lags minutes anyway.
        # NOTE: never write `(Get-Date) - $x -gt [TimeSpan]...` unparenthesized -
        # comparison binding mangles the parse; compare .TotalMinutes instead.
        $shipSyncElapsed = ((Get-Date) - $script:lastShipSync).TotalMinutes
        if ($shipSyncElapsed -gt 5) {
            $script:lastShipSync = Get-Date
            try { Sync-ShippedQuantities $sess.Company } catch {
                Write-Host "  [!] shipped-qty sync failed: $_" -ForegroundColor Yellow
            }
        }
        # On-change import: launch the AutoIt importer once per sweep if any
        # build rows were written. The 5-min scheduled task remains as a
        # backstop for runs that fail (Sage busy, dialogs, etc).
        if ($script:asmNeedsImport) {
            $script:asmNeedsImport = $false
            # Accept the renamed copy too - some filenames became
            # un-createable on the Sage box (pending-delete name lock).
            $imp = @('import_assemblies.ps1', 'asm_import_run.ps1') |
                ForEach-Object { Join-Path $PSScriptRoot $_ } |
                Where-Object { Test-Path $_ } | Select-Object -First 1
            if ($imp) {
                Write-Host "  [.] launching assembly import ($([IO.Path]::GetFileName($imp)))" -ForegroundColor DarkGray
                # Imports drive the Sage GUI - if this bridge is running in
                # session 0 (watchdog-spawned while nobody was logged on) a
                # direct launch can't see the window. Route through the
                # interactive import task first; fall back to a local launch.
                $viaTask = $false
                try {
                    Start-ScheduledTask -TaskName 'RATECHASSEMBLYIMPORT' -ErrorAction Stop
                    $viaTask = $true
                } catch { }
                if (-not $viaTask) { Start-HiddenScript $imp }
            }
        }
        if ($script:adjNeedsImport) {
            $script:adjNeedsImport = $false
            $imp = @('import_adjustments.ps1', 'adj_import_run.ps1') |
                ForEach-Object { Join-Path $PSScriptRoot $_ } |
                Where-Object { Test-Path $_ } | Select-Object -First 1
            if ($imp) {
                Write-Host "  [.] launching adjustments import ($([IO.Path]::GetFileName($imp)))" -ForegroundColor DarkGray
                Start-HiddenScript $imp
            }
        }
    } catch {
        Write-Host "[!] sweep failed: $_" -ForegroundColor Red
        # Session may be broken - reopen fresh next sweep
        try { if ($sess) { $sess.Session.End() } } catch { }
        $sess = $null
    }
    Start-Sleep -Seconds $POLL_SECONDS
}

