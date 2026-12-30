# Read-only check from Physical. No credentials, writes, service restarts or SQL.
# Works in Windows PowerShell 5.1 and PowerShell 7.
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)]
    [ValidatePattern('^[0-9a-fA-F]{40}$')]
    [string]$ExpectedSha,
    [string]$Config = 'D:\PerimeterHA\node.json',
    [string]$Gateway = 'http://172.31.0.97:5051',
    [switch]$Json
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Net.Http
try {
    $settings = [System.IO.File]::ReadAllText($Config) | ConvertFrom-Json
    $peers = @($settings.nodes | Select-Object id,url)
    $settings = $null
} catch {
    throw 'Unable to read the HA node configuration. Run on Physical or supply -Config.'
}
if ($peers.Count -ne 3 -or @($peers.id | Sort-Object -Unique).Count -ne 3) {
    throw 'The HA configuration must list three different nodes.'
}
function Get-PerimeterOrigin([string]$Address) {
    $endpoint = [uri]$Address
    if (-not $endpoint.IsAbsoluteUri -or $endpoint.Scheme -notin @('http','https') -or
        $endpoint.UserInfo -or $endpoint.AbsolutePath -ne '/' -or $endpoint.Query -or $endpoint.Fragment) {
        throw 'Invalid configured service origin.'
    }
    return $endpoint.GetLeftPart([System.UriPartial]::Authority)
}
$transport = New-Object System.Net.Http.HttpClientHandler
$transport.UseProxy = $false
$transport.AllowAutoRedirect = $false
$transport.UseDefaultCredentials = $false
$client = New-Object System.Net.Http.HttpClient($transport)
$client.Timeout = [TimeSpan]::FromSeconds(7)
$client.MaxResponseContentBufferSize = 32768
function Read-PerimeterHealth([string]$Address) {
    $response = $null
    try {
        $response = $client.GetAsync($Address).GetAwaiter().GetResult()
        $body = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
        return [pscustomobject]@{Http=[int]$response.StatusCode; Body=$body}
    } catch {
        return [pscustomobject]@{Http=0; Body=$null}
    } finally {
        if ($null -ne $response) { $response.Dispose() }
    }
}
try {
    $gatewayUrl = Get-PerimeterOrigin $Gateway
    $live = Read-PerimeterHealth "$gatewayUrl/health/live"
    $ready = Read-PerimeterHealth "$gatewayUrl/health/ready"
    $backup = Read-PerimeterHealth "$gatewayUrl/health/reports"
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $nodes = @(foreach ($peer in $peers) {
        $origin = Get-PerimeterOrigin $peer.url
        $probe = Read-PerimeterHealth "$origin/health"
        $data = $probe.Body
        $identity = $probe.Http -eq 200 -and $data.node -ceq $peer.id
        $release = if ($identity -and $data.release_sha -match '^[a-fA-F0-9]{40}$') { $data.release_sha } else { '' }
        $role = if (-not $identity) { 'unknown' } elseif ($data.active -eq $true) { 'active' } else { 'standby' }
        $fresh = $identity -and $null -ne $data.sample_age -and [double]$data.sample_age -ge 0 -and
                 ([double]$data.sample_age + $watch.Elapsed.TotalSeconds) -le 10
        $state = if (-not $identity) { 'NO_RESPONSE' }
                 elseif (-not $release) { 'OLD_OR_UNKNOWN' }
                 elseif ($release -ne $ExpectedSha) { 'OTHER_RELEASE' }
                 elseif (-not $fresh) { 'STALE' }
                 elseif ($data.faulted -ne $false) { 'FAULTED' }
                 elseif ($data.rfid_only -eq $true) { 'RFID_DEGRADED' }
                 elseif ($data.prepared -ne $true) { 'NOT_READY' }
                 elseif ($data.active -eq $true -and $data.healthy -ne $true) { 'NOT_READY' }
                 elseif ($data.pending -eq $true -and $data.qualification -ne 'passed') { 'UNQUALIFIED' }
                 elseif ($data.pending -eq $true -and $data.active -eq $true) { 'TRIAL' }
                 elseif ($data.pending -eq $true) { 'STANDBY_TRIAL_PENDING' }
                 else { 'OK' }
        [pscustomobject]@{
            Node=$peer.id; Role=$role; State=$state; Epoch=$data.epoch; Expected=($release -eq $ExpectedSha)
            ReportSource=($identity -and $data.report_reads_enabled -eq $true)
            Release=$release; Pending=$data.pending; Qualification=$data.qualification
        }
    })
    $versions = @($nodes | Where-Object { $_.Expected }).Count -eq 3
    $coherent = @($nodes | Where-Object { $_.Role -eq 'active' }).Count -eq 1 -and
                @($nodes.Epoch | Sort-Object -Unique).Count -eq 1 -and $null -ne $nodes[0].Epoch -and
                $watch.Elapsed.TotalSeconds -le 10
    $haOk = $coherent -and @($nodes | Where-Object { $_.State -notin @('OK','STANDBY_TRIAL_PENDING') }).Count -eq 0
    $gatewayOk = $live.Http -eq 200 -and $live.Body.status -eq 'live' -and $live.Body.release_sha -eq $ExpectedSha
    $primary = $ready.Http -eq 200 -and $ready.Body.status -eq 'ok' -and $ready.Body.release_sha -eq $ExpectedSha
    $copy = $backup.Http -eq 200 -and $backup.Body.configured -eq $true -and
            $backup.Body.status -eq 'available' -and $backup.Body.release_sha -eq $ExpectedSha
    $result = [pscustomobject]@{
        ExpectedSha=$ExpectedSha
        Nodes=$nodes
        AllNodesUpdated=$versions
        HaReady=$haOk
        ReportSources=@($nodes | Where-Object { $_.ReportSource }).Count
        GatewayRelease=$live.Body.release_sha
        GatewayUpdated=$gatewayOk
        LiveOwnerReady=$primary
        ReserveAvailable=$copy
        ReserveFresh=($copy -and $backup.Body.stale -eq $false)
        Ready=($haOk -and $gatewayOk -and $primary -and $copy -and $backup.Body.stale -eq $false -and
               @($nodes | Where-Object { $_.ReportSource }).Count -eq 3)
    }
    if ($Json) {
        $result | ConvertTo-Json -Depth 5
    } else {
        $nodes | Format-Table Node,Role,State,Epoch,Expected,ReportSource -AutoSize
        $result | Select-Object -Property * -ExcludeProperty Nodes | Format-List
        if (-not $gatewayOk) { Write-Output 'Check the independent gateway release on ub22.' }
        if ($copy -and -not $result.ReserveFresh) { Write-Output 'Reserve available but stale. Check its time before use.' }
        if ($copy) { Write-Output "Reports: $gatewayUrl/reports" }
    }
} finally {
    $client.Dispose()
}
