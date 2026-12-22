#requires -Version 7.3
<#
.SYNOPSIS
Builds and validates local Linux VMAccess code on a disposable Azure VM.
.DESCRIPTION
Requires Azure CLI login, WSL Ubuntu with make/zip/python3, resource creation
permissions, and permission to assign Storage Blob Data Contributor.
No inbound ports are opened. All guest work uses CustomScript, not SSH.
Disk check/repair is deliberately excluded: it can damage mounted filesystems.
.EXAMPLE
.\TestScripts\Test-VmAccessLinux.ps1 -Region centraluseuap
.EXAMPLE
.\TestScripts\Test-VmAccessLinux.ps1 -TestCase password-reset,ssh-recovery -KeepResources
#>
[CmdletBinding()]
param(
    [string] $Region = 'centraluseuap',
    [string] $VmSize = 'Standard_D2s_v5',
    [string] $SubscriptionId,
    [string] $OutputDirectory,
    [string] $WslDistribution = 'Ubuntu',
    [string] $ResumeFrom,
    [string[]] $TestCase = @(),
    [switch] $KeepResources,
    [switch] $ValidateOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$script:RunId = [guid]::NewGuid().ToString()
$script:LastUpdate = [DateTime]::UtcNow
$script:Secrets = [Collections.Generic.List[string]]::new()
$script:Results = [Collections.Generic.List[object]]::new()
$script:Account = $null
$script:Token = $null
$script:TokenExpiry = [DateTime]::MinValue
$script:ArmBase = ''
$script:VmId = ''
$script:StorageName = ''
$script:GroupCreated = $false
$script:VmCreated = $false
$script:DiagnosticsFailed = $false
$script:TracePath = ''
$script:Deadline = [DateTime]::UtcNow.AddHours(24)
$script:OperationDeadline = $script:Deadline

function Get-RemainingSeconds([DateTime] $End = $script:OperationDeadline) {
    if ($End -gt $script:Deadline) { $End = $script:Deadline }
    $remaining = ($End - [DateTime]::UtcNow).TotalSeconds
    if ($remaining -lt 1) { throw 'Validation operation deadline has elapsed.' }
    return [int][math]::Floor($remaining)
}

function Get-OperationDeadline([int] $TimeoutSeconds) {
    $end = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    if ($end -gt $script:OperationDeadline) { $end = $script:OperationDeadline }
    return $end
}

function Wait-Operation([int] $Seconds) {
    Start-Sleep -Seconds ([math]::Min($Seconds, (Get-RemainingSeconds)))
    $null = Get-RemainingSeconds
}

function Invoke-ValidationWatchdog([string] $Source, [int] $TimeoutSeconds = 86400,
    [int] $IdleTimeoutSeconds = 600) {
    $start = [Diagnostics.ProcessStartInfo]::new((Join-Path $PSHOME 'pwsh.exe'))
    $start.UseShellExecute = $false
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    foreach ($arg in @('-NoProfile', '-NonInteractive', '-OutputFormat', 'Text', '-EncodedCommand',
        [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($Source)))) {
        $start.ArgumentList.Add($arg)
    }
    $process = [Diagnostics.Process]::Start($start)
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $idle = [Diagnostics.Stopwatch]::StartNew()
    $drain = $null
    try {
        $readers = @($process.StandardOutput, $process.StandardError)
        $pending = @($readers[0].ReadLineAsync(), $readers[1].ReadLineAsync())
        while ($true) {
            for ($index = 0; $index -lt $pending.Count; $index++) {
                if ($null -ne $pending[$index] -and $pending[$index].IsCompleted) {
                    $line = $pending[$index].GetAwaiter().GetResult()
                    if ($null -eq $line) { $pending[$index] = $null; continue }
                    if ($index -eq 0) { [Console]::Out.WriteLine($line) }
                    else { [Console]::Error.WriteLine($line) }
                    $idle.Restart()
                    $pending[$index] = $readers[$index].ReadLineAsync()
                }
            }
            if ($process.HasExited) {
                if ($null -eq $pending[0] -and $null -eq $pending[1]) { break }
                if ($null -eq $drain) { $drain = [Diagnostics.Stopwatch]::StartNew() }
                if ($drain.Elapsed.TotalSeconds -ge 10) { throw 'Validation worker output stream timed out.' }
            }
            if ($watch.Elapsed.TotalSeconds -ge $TimeoutSeconds) {
                throw "Validation watchdog timed out after $TimeoutSeconds seconds. Azure resources may remain; inspect resources.json."
            }
            if ($idle.Elapsed.TotalSeconds -ge $IdleTimeoutSeconds) {
                throw "Validation worker made no progress for $IdleTimeoutSeconds seconds. Azure resources may remain; inspect resources.json."
            }
            Start-Sleep -Milliseconds 100
        }
        if ($process.ExitCode -ne 0) { throw "Validation process failed (exit $($process.ExitCode)); see trace.log." }
    }
    finally {
        if (-not $process.HasExited) {
            $process.Kill($true)
            if (-not $process.WaitForExit(10000)) { Write-Warning 'Validation process did not exit after termination.' }
        }
        $process.Dispose()
    }
}

function Protect-Text([string] $Text) {
    foreach ($secret in $script:Secrets) {
        if ($secret) { $Text = $Text.Replace($secret, '<redacted>') }
    }
    $Text -replace '(?i)([?&](?:sig|skoid|sktid|skt|ske|sks|skv|se|sp|sv|sr)=)[^&\s"''<>]+', '$1<redacted>'
}

function Write-Step([string] $Message) {
    $line = "[$([DateTime]::UtcNow.ToString('o'))] runCorrelationId=$script:RunId $(Protect-Text $Message)"
    Write-Host $line
    if ($script:TracePath) {
        try { Add-Content -LiteralPath $script:TracePath -Value $line -Encoding utf8 }
        catch { Write-Warning (Protect-Text "TRACE WRITE FAILED: $($_.Exception.Message)") -WarningAction Continue }
    }
    $script:LastUpdate = [DateTime]::UtcNow
}

function Write-JsonFile([string] $Path, $Value) {
    [IO.File]::WriteAllText($Path, (ConvertTo-Json -InputObject $Value -Depth 60), [Text.UTF8Encoding]::new($false))
}

function Remove-PrivateArguments {
    try {
        Get-ChildItem -LiteralPath $script:PrivateDirectory -File | Remove-Item -Force
        [IO.Directory]::Delete($script:PrivateDirectory)
    }
    catch [Management.Automation.ItemNotFoundException], [IO.DirectoryNotFoundException] {
        if (Test-Path -LiteralPath $script:PrivateDirectory) { throw }
        Write-Step "Private argument directory already absent: $script:PrivateDirectory"
    }
}

function Invoke-Native {
    param([string] $Executable, [string[]] $Arguments, [string] $Activity, [int] $TimeoutSeconds = 300)
    $end = Get-OperationDeadline $TimeoutSeconds
    $null = Get-RemainingSeconds $end
    $id = [guid]::NewGuid().ToString()
    Write-Step "START $Activity; clientCorrelationId=$id"
    $inputJson = @{ executable = $Executable; arguments = $Arguments } | ConvertTo-Json -Depth 60 -Compress
    $source = @'
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
$document = [Text.Json.JsonDocument]::Parse([Console]::In.ReadToEnd())
try {
    $tool = $document.RootElement.GetProperty('executable').GetString()
    $nativeArguments = @($document.RootElement.GetProperty('arguments').EnumerateArray() | ForEach-Object { $_.GetString() })
}
finally { $document.Dispose() }
& $tool @nativeArguments
exit $LASTEXITCODE
'@
    $start = [Diagnostics.ProcessStartInfo]::new((Join-Path $PSHOME 'pwsh.exe'))
    $start.UseShellExecute = $false
    $start.RedirectStandardInput = $true
    $start.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    foreach ($arg in @('-NoProfile', '-NonInteractive', '-EncodedCommand',
        [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($source)))) {
        $start.ArgumentList.Add($arg)
    }
    $process = $null
    $watch = [Diagnostics.Stopwatch]::StartNew()
    try {
        $process = [Diagnostics.Process]::Start($start)
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        $process.StandardInput.AutoFlush = $true
        $stdin = $process.StandardInput.WriteAsync($inputJson)
        $inputClosed = $false
        while ($true) {
            if (-not $inputClosed -and $stdin.IsCompleted) {
                $null = $stdin.GetAwaiter().GetResult()
                $process.StandardInput.Close()
                $inputClosed = $true
            }
            if ($process.WaitForExit(100)) { break }
            if ([DateTime]::UtcNow -ge $end -or [DateTime]::UtcNow -ge $script:Deadline) {
                throw "Timeout: $Activity; clientCorrelationId=$id"
            }
            if (([DateTime]::UtcNow - $script:LastUpdate).TotalSeconds -ge 30) {
                Write-Step "Still $Activity ($([int]$watch.Elapsed.TotalSeconds)s); clientCorrelationId=$id"
            }
        }
        $streamWait = [math]::Min(10, (Get-RemainingSeconds $end)) * 1000
        if (-not [Threading.Tasks.Task]::WhenAll([Threading.Tasks.Task[]]@($stdin, $stdout, $stderr)).Wait([int]$streamWait)) {
            throw "Output stream timeout: $Activity; clientCorrelationId=$id"
        }
        $out = $stdout.GetAwaiter().GetResult()
        $err = $stderr.GetAwaiter().GetResult()
        # Only persist response IDs from CLI debug output, never its credentials or bodies.
        foreach ($match in [regex]::Matches($err, "(?im)['""]?(x-ms-(?:correlation-request-id|request-id|client-request-id))['""]?\s*:\s*['""]?([a-z0-9-]+)")) {
            Write-Step "$Activity; clientCorrelationId=$id; $($match.Groups[1].Value)=$($match.Groups[2].Value)"
        }
        if ($process.ExitCode -ne 0) {
            # Keep multiline CLI errors, but not debug HTTP bodies or request credentials.
            $inCliError = $false
            $errorLines = ($err -split "`n" | ForEach-Object {
                if ($_ -match '^(DEBUG|INFO|WARNING|ERROR):') { $inCliError = $_ -match '^ERROR:' }
                if ($inCliError -or $_ -match 'not found|not recognized|can.t be used|unrecognized arguments') { $_ }
            }) -join "`n"
            if ($Executable -ne 'az') { $errorLines = $err + $out }
            if (-not $errorLines) { $errorLines = "Native exit code $($process.ExitCode)" }
            throw "$(Protect-Text $errorLines); activity=$Activity; clientCorrelationId=$id"
        }
        Write-Step "DONE $Activity; clientCorrelationId=$id"
        return $out.Trim()
    }
    finally {
        if ($process) {
            if (-not $process.HasExited) {
                $process.Kill($true)
                if (-not $process.WaitForExit(10000)) { Write-Warning "Process did not exit after termination: $Activity" }
            }
            $process.Dispose()
        }
    }
}

function Invoke-Az([string[]] $Arguments, [string] $Activity, [int] $TimeoutSeconds = 300) {
    $argsForAz = $Arguments + @('--output', 'json', '--debug')
    if ($script:Account -and $Arguments[0] -ne 'cloud') { $argsForAz += @('--subscription', $script:Account.id) }
    $text = Invoke-Native 'az' $argsForAz $Activity -TimeoutSeconds $TimeoutSeconds
    if ($text) { return ConvertFrom-Json $text -AsHashtable }
}

function Get-ArmToken {
    if ([DateTime]::UtcNow -ge $script:TokenExpiry) {
        $tokenResult = Invoke-Az @('account', 'get-access-token', '--resource', $script:ArmBase) 'refreshing ARM token' -TimeoutSeconds 120
        $script:Token = $tokenResult.accessToken
        $script:Secrets.Add($script:Token)
        if ($tokenResult.ContainsKey('expires_on')) {
            $expires = [DateTimeOffset]::FromUnixTimeSeconds([long]$tokenResult.expires_on).UtcDateTime
        }
        elseif ($tokenResult.ContainsKey('expiresOn')) {
            $expires = [DateTimeOffset]::Parse($tokenResult.expiresOn, [Globalization.CultureInfo]::InvariantCulture).UtcDateTime
        }
        else { throw 'Azure CLI did not return an ARM token expiry.' }
        $script:TokenExpiry = $expires.AddMinutes(-5)
        if ($script:TokenExpiry -le [DateTime]::UtcNow) { throw 'Azure CLI returned an ARM token expiring in less than five minutes; refresh the Azure login.' }
    }
    return $script:Token
}

function Invoke-HttpRequest {
    param([string] $Method, [string] $Uri, [hashtable] $Headers, [string] $Body,
        [int] $TimeoutSeconds = 120)
    $client = [Net.Http.HttpClient]::new()
    $request = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::new($Method), $Uri)
    $response = $null
    try {
        $client.Timeout = [TimeSpan]::FromSeconds($TimeoutSeconds)
        foreach ($header in $Headers.GetEnumerator()) { $request.Headers.Add($header.Key, [string]$header.Value) }
        if ($Body) { $request.Content = [Net.Http.StringContent]::new($Body, [Text.Encoding]::UTF8, 'application/json') }
        # Buffer the entire response under one timeout, not a timeout per stream read.
        $pending = $client.SendAsync($request, [Net.Http.HttpCompletionOption]::ResponseContentRead)
        if (-not $pending.Wait($TimeoutSeconds * 1000)) {
            throw [TimeoutException]::new("HTTP request timed out after $TimeoutSeconds seconds.")
        }
        $response = $pending.GetAwaiter().GetResult()
        $responseHeaders = @{}
        foreach ($header in $response.Headers) { $responseHeaders[$header.Key] = @($header.Value) }
        return @{
            StatusCode = [int]$response.StatusCode
            Headers = $responseHeaders
            Content = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
        }
    }
    finally {
        if ($response) { $response.Dispose() }
        $request.Dispose()
        $client.Dispose()
    }
}

function Invoke-Arm {
    param([string] $Method, [string] $Uri, [hashtable] $Body, [switch] $AllowFailure)
    if (-not $Uri.StartsWith('https://')) { $Uri = "$script:ArmBase$Uri" }
    if (([uri]$Uri).Authority -ne ([uri]$script:ArmBase).Authority) { throw 'Refusing to send ARM credentials to another host.' }
    $previousDeadline = $script:OperationDeadline
    $attempts = if ($Method -eq 'GET') { 3 } else { 1 }
    $budget = if ($Method -eq 'GET') { 390 } else { 240 }
    $script:OperationDeadline = Get-OperationDeadline $budget
    try {
    for ($attempt = 1; $attempt -le $attempts; $attempt++) {
    $null = Get-RemainingSeconds
    $id = [guid]::NewGuid().ToString()
    $traceUri = ([uri]$Uri).GetLeftPart([UriPartial]::Path)
    Write-Step "$Method $traceUri; clientCorrelationId=$id"
    $headers = @{
        Authorization = "Bearer $(Get-ArmToken)"
        'x-ms-client-request-id' = $id
        'x-ms-correlation-request-id' = $id
        'x-ms-return-client-request-id' = 'true'
    }
    $arguments = @{
        Method = $Method; Uri = $Uri; Headers = $headers
        TimeoutSeconds = [math]::Min(120, (Get-RemainingSeconds))
    }
    if ($null -ne $Body) { $arguments.Body = $Body | ConvertTo-Json -Depth 60 -Compress }
    try { $response = Invoke-HttpRequest @arguments }
    catch {
        $exception = $_.Exception
        while ($null -ne $exception -and $exception -isnot [TimeoutException] -and
            $exception -isnot [OperationCanceledException]) {
            $exception = $exception.InnerException
        }
        if ($null -eq $exception -or $attempt -ge $attempts) { throw }
        Write-Step "ARM GET timed out on attempt $attempt/$attempts; retrying in 5s; clientCorrelationId=$id"
        Wait-Operation 5
        continue
    }
    $correlation = $response.Headers['x-ms-correlation-request-id'] -join ','
    $requestId = $response.Headers['x-ms-request-id'] -join ','
    Write-Step "HTTP $($response.StatusCode); clientCorrelationId=$id; correlationId=$correlation; requestId=$requestId"
    $data = if ($response.Content) { ConvertFrom-Json $response.Content -AsHashtable } else { @{} }
    if ($data.ContainsKey('properties') -and $data.properties.ContainsKey('correlationId')) {
        Write-Step "deployment correlationId=$($data.properties.correlationId)"
    }
    $result = @{ StatusCode = [int]$response.StatusCode; Body = $data; Headers = $response.Headers }
    if ($response.StatusCode -ge 400 -and -not $AllowFailure) {
        throw "ARM $Method failed: $(Protect-Text ($data | ConvertTo-Json -Depth 30 -Compress)); correlationId=$correlation; clientCorrelationId=$id"
    }
    return $result
    }
    }
    finally { $script:OperationDeadline = $previousDeadline }
}

function Set-ArmResource {
    param([string] $Uri, [hashtable] $Body, [int] $TimeoutSeconds = 1800, [string] $ExpectedFailure = '')
    $previousDeadline = $script:OperationDeadline
    $script:OperationDeadline = Get-OperationDeadline $TimeoutSeconds
    try {
    $null = Get-RemainingSeconds
    $response = Invoke-Arm PUT $Uri $Body -AllowFailure
    $asyncUri = $response.Headers['Azure-AsyncOperation'] | Select-Object -First 1
    $operationError = ''
    if ($response.StatusCode -ge 400) {
        $operationError = $response.Body | ConvertTo-Json -Depth 40 -Compress
    }
    elseif ($asyncUri) {
        while ($true) {
            Wait-Operation 10
            Write-Step "Waiting for ARM operation on $Uri"
            $poll = (Invoke-Arm GET $asyncUri).Body
            if ($poll.status -eq 'Succeeded') { break }
            if ($poll.status -in @('Failed', 'Canceled')) {
                $operationError = $poll | ConvertTo-Json -Depth 40 -Compress
                break
            }
        }
    }
    $resource = (Invoke-Arm GET $Uri -AllowFailure).Body
    while (-not $operationError -and $resource.ContainsKey('properties') -and
        $resource.properties.ContainsKey('provisioningState') -and
        $resource.properties.provisioningState -notin @('Succeeded', 'Failed', 'Canceled')) {
        Wait-Operation 10
        Write-Step "Waiting for provisioning on $Uri"
        $resource = (Invoke-Arm GET $Uri).Body
    }
    if ($resource.ContainsKey('properties') -and $resource.properties.ContainsKey('provisioningState') -and
        $resource.properties.provisioningState -in @('Failed', 'Canceled')) {
        $operationError += $resource | ConvertTo-Json -Depth 40 -Compress
    }
    if ($ExpectedFailure) {
        if (-not $operationError -or $operationError -notlike "*$ExpectedFailure*") {
            throw "Expected extension failure '$ExpectedFailure', got: $(Protect-Text $operationError)"
        }
        Write-Step "Observed expected failure: $ExpectedFailure"
    }
    elseif ($operationError) { throw "Provisioning failed: $(Protect-Text $operationError)" }
    return $resource
    }
    finally { $script:OperationDeadline = $previousDeadline }
}

function Deploy-Template([string] $Name, [object[]] $Resources, [hashtable] $Parameters = @{}, [hashtable] $Values = @{}) {
    $uri = "$script:GroupId/providers/Microsoft.Resources/deployments/$Name`?api-version=2022-09-01"
    $null = Set-ArmResource $uri @{
        properties = @{
            mode = 'Incremental'; parameters = $Values
            template = @{
                '$schema' = 'https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#'
                contentVersion = '1.0.0.0'; parameters = $Parameters; resources = $Resources
            }
        }
    }
}

function Invoke-Storage([string[]] $Arguments, [string] $Activity) {
    $previousDeadline = $script:OperationDeadline
    $script:OperationDeadline = Get-OperationDeadline 600
    try {
    while ($true) {
        $null = Get-RemainingSeconds
        try {
            return Invoke-Az (@('storage') + $Arguments + @('--account-name', $script:StorageName, '--auth-mode', 'login')) $Activity -TimeoutSeconds 180
        }
        catch {
            if ($_.Exception.Message -notmatch 'AuthorizationPermissionMismatch|AuthorizationFailure|Forbidden|403|do not have the required permissions' -or
                [DateTime]::UtcNow -ge $script:OperationDeadline) { throw }
            Write-Step "Storage RBAC not ready for $Activity; retrying in 20s."
            Wait-Operation 20
        }
    }
    }
    finally { $script:OperationDeadline = $previousDeadline }
}

function New-BlobSas([string] $Name, [string] $Permissions = 'r') {
    $uri = Invoke-Storage @('blob', 'generate-sas', '--container-name', 'validation', '--name', $Name,
        '--permissions', $Permissions, '--expiry', [DateTime]::UtcNow.AddHours(6).ToString('yyyy-MM-ddTHH:mm:ssZ'),
        '--as-user', '--https-only', '--full-uri') "creating delegated SAS for $Name"
    $script:Secrets.Add($uri)
    return $uri
}

function Send-Blob([string] $Path, [string] $Name) {
    $null = Invoke-Storage @('blob', 'upload', '--container-name', 'validation', '--name', $Name,
        '--file', $Path, '--overwrite', 'true', '--no-progress') "uploading $Name"
}

function Set-Extension([string] $Name, [string] $Publisher, [string] $Type, [string] $Version,
    [hashtable] $Protected, [hashtable] $Settings = @{}, [string] $ExpectedFailure = '') {
    Set-ArmResource "$script:VmId/extensions/$Name`?api-version=2024-07-01" @{
        location = $Region
        properties = @{
            publisher = $Publisher; type = $Type; typeHandlerVersion = $Version
            autoUpgradeMinorVersion = $true; enableAutomaticUpgrade = $false
            forceUpdateTag = [guid]::NewGuid().ToString()
            settings = $Settings; protectedSettings = $Protected
        }
    } -ExpectedFailure $ExpectedFailure
}

function Invoke-Guest([hashtable] $Request) {
    $id = [guid]::NewGuid().ToString('N')
    $marker = "VMACCESS_RESULT_${id}:"
    $Request.marker = $marker
    $Request.correlationId = $id
    $payload = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(($Request | ConvertTo-Json -Depth 30 -Compress)))
    $command = "umask 077; timeout --signal=TERM --kill-after=30s 600s python3 Test-VmAccessGuest.py '$payload'"
    Write-Step "CustomScript operation=$($Request.operation); guestCorrelationId=$id"
    $null = Set-Extension 'VmAccessValidationCSE' 'Microsoft.Azure.Extensions' 'CustomScript' '2.1' @{
        fileUris = @($script:GuestUri); commandToExecute = $command
    }
    $view = (Invoke-Arm GET "$script:VmId/extensions/VmAccessValidationCSE`?api-version=2024-07-01&`$expand=instanceView").Body
    $messages = @()
    foreach ($field in @('statuses', 'substatuses')) {
        if ($view.properties.instanceView.ContainsKey($field)) {
            $messages += @($view.properties.instanceView[$field])
        }
    }
    foreach ($status in $messages) {
        if ($status.ContainsKey('message') -and $status.message.Contains($marker)) {
            $line = ($status.message -split "`n" | Where-Object { $_.Contains($marker) } | Select-Object -Last 1)
            return ConvertFrom-Json $line.Substring($line.IndexOf($marker) + $marker.Length) -AsHashtable
        }
    }
    throw "CustomScript returned no matching completion marker; guestCorrelationId=$id"
}

function Invoke-GuestCommand([string] $Command) {
    (Invoke-Guest @{ operation = 'command'; command = $Command.Replace("`r`n", "`n") }).stdout
}

function Set-VmAccess([hashtable] $Protected, [hashtable] $Settings = @{}, [string] $ExpectedFailure = '') {
    # A stable major/minor and disabled automatic upgrades keep the patched directory active.
    $null = Set-Extension 'VMAccessForLinux' 'Microsoft.OSTCExtensions' 'VMAccessForLinux' '1.5' $Protected $Settings $ExpectedFailure
    if ($script:Patched) { $null = Invoke-Guest @{ operation = 'verify_payload'; sha256 = $script:PackageHash } }
}

function Assert-Account([string] $Username, [hashtable] $Expected) {
    $null = Invoke-Guest (@{ operation = 'account'; username = $Username } + $Expected)
}

function New-TestPassword {
    $value = 'Va!' + [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(20)) + 'z9'
    $script:Secrets.Add($value)
    return $value
}

function Save-GuestLogs([string] $Reason) {
    $previousDeadline = $script:OperationDeadline
    $script:OperationDeadline = Get-OperationDeadline 900
    try {
    $name = "logs-$Reason-$([guid]::NewGuid().ToString('N')).tar.gz"
    $uri = New-BlobSas $name 'cw'
    # Log collection is itself a CSE invocation and does not rely on VMAccess or SSH.
    $null = Invoke-Guest @{ operation = 'collect'; uploadUri = $uri }
    $path = Join-Path $script:OutputDirectory $name
    $null = Invoke-Storage @('blob', 'download', '--container-name', 'validation', '--name', $name,
        '--file', $path, '--overwrite', 'true', '--no-progress') "downloading diagnostic archive $name"
    if ((Get-Item -LiteralPath $path).Length -eq 0) { throw 'Downloaded log archive is empty.' }
    Write-Step "Diagnostic archive saved to $path (may contain guest secrets; keep private)."
    }
    finally { $script:OperationDeadline = $previousDeadline }
}

function Invoke-Case([string] $Name, [scriptblock] $Body) {
    if ($TestCase.Count -and $Name -notin $TestCase) { return }
    if ([DateTime]::UtcNow -ge $script:Deadline) { throw 'The 24-hour validation deadline has elapsed.' }
    $script:CurrentCase = $Name
    Write-Step "TEST START $Name"
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $snapshot = (Invoke-Guest @{ operation = 'snapshot' }).snapshot
    try {
        & $Body $snapshot
        $script:Results.Add(@{ name = $Name; status = 'Passed'; seconds = [int]$watch.Elapsed.TotalSeconds })
        Write-Step "TEST PASS $Name"
    }
    catch {
        $message = Protect-Text $_.Exception.Message
        $script:Results.Add(@{ name = $Name; status = 'Failed'; error = $message; seconds = [int]$watch.Elapsed.TotalSeconds })
        Write-Step "TEST FAIL $Name`: $message"
        try { Save-GuestLogs $Name }
        catch {
            $script:DiagnosticsFailed = $true
            Write-Step "LOG COLLECTION FAILED: $($_.Exception.Message). Resources will be retained."
        }
    }
    finally {
        # Restore per-case SSH/firewall/OVF/sudo/account state even after a failure.
        $null = Invoke-Guest @{ operation = 'restore'; snapshot = $snapshot }
        Write-JsonFile (Join-Path $script:OutputDirectory 'results.json') @($script:Results)
    }
}

function Invoke-Suite {
    Invoke-Case 'password-reset' {
        $old = New-TestPassword
        $new = New-TestPassword
        Set-VmAccess @{ username = 'vmaccess-password'; password = $old }
        Assert-Account 'vmaccess-password' @{ password = $old; passwordless = $false; expiration = -1 }
        Set-VmAccess @{ username = 'vmaccess-password'; password = $new }
        Assert-Account 'vmaccess-password' @{ password = $new; rejected_password = $old; passwordless = $false }
        $null = Invoke-GuestCommand "/usr/sbin/sshd -t; /usr/sbin/sshd -T | grep '^passwordauthentication yes' > /dev/null"
    }
    Invoke-Case 'key-formats' {
        foreach ($format in @('rsa', 'ed25519', 'ssh2', 'certificate')) {
            $key = Invoke-Guest @{ operation = 'key'; format = $format }
            $username = "vmaccess-$format"
            Set-VmAccess @{ username = $username; ssh_key = $key.setting }
            Assert-Account $username @{ keys = @($key.publicKey); passwordless = $true }
        }
    }
    Invoke-Case 'key-rotation' {
        $first = Invoke-Guest @{ operation = 'key'; format = 'rsa' }
        $second = Invoke-Guest @{ operation = 'key'; format = 'ed25519' }
        Set-VmAccess @{ username = 'vmaccess-rotate'; ssh_key = $first.setting }
        Set-VmAccess @{ username = 'vmaccess-rotate'; ssh_key = $second.setting }
        Assert-Account 'vmaccess-rotate' @{ keys = @($first.publicKey, $second.publicKey); onlyKeys = $true }
        Set-VmAccess @{ username = 'vmaccess-rotate'; ssh_key = $first.setting; remove_prior_keys = $true }
        Assert-Account 'vmaccess-rotate' @{ keys = @($first.publicKey); absentKeys = @($second.publicKey); onlyKeys = $true }
    }
    Invoke-Case 'password-and-key' {
        $key = Invoke-Guest @{ operation = 'key'; format = 'rsa' }
        $password = New-TestPassword
        Set-VmAccess @{ username = 'vmaccess-both'; password = $password; ssh_key = $key.setting }
        Assert-Account 'vmaccess-both' @{ password = $password; keys = @($key.publicKey); passwordless = $false }
    }
    Invoke-Case 'sudo-preservation' {
        $password = New-TestPassword
        Set-VmAccess @{ username = 'vmaccess-sudo1'; password = $password }
        Set-VmAccess @{ username = 'vmaccess-sudo2'; password = $password; enable_passwordless_access = $true }
        Assert-Account 'vmaccess-sudo1' @{ password = $password; passwordless = $false }
        Assert-Account 'vmaccess-sudo2' @{ password = $password; passwordless = $true }
        Set-VmAccess @{ username = 'vmaccess-sudo2'; password = $password; enable_passwordless_access = $false }
        Assert-Account 'vmaccess-sudo2' @{ passwordless = $false }
        $key = Invoke-Guest @{ operation = 'key'; format = 'rsa' }
        Set-VmAccess @{ username = 'vmaccess-sudo1'; password = ''; ssh_key = $key.setting }
        Assert-Account 'vmaccess-sudo1' @{ password = $password; keys = @($key.publicKey); passwordless = $true }
        Set-VmAccess @{ remove_user = 'vmaccess-sudo2' }
        Assert-Account 'vmaccess-sudo1' @{ password = $password; passwordless = $true }
    }
    Invoke-Case 'expiration' {
        foreach ($days in @(30, -2)) {
            $date = [DateTime]::UtcNow.Date.AddDays($days)
            $key = Invoke-Guest @{ operation = 'key'; format = 'rsa' }
            $user = if ($days -gt 0) { 'vmaccess-future' } else { 'vmaccess-expired' }
            $password = New-TestPassword
            Set-VmAccess @{ username = $user; password = $password; ssh_key = $key.setting; expiration = $date.ToString('yyyy-MM-dd') }
            Assert-Account $user @{ password = $password; keys = @($key.publicKey); expiration = [int]($date - [DateTime]'1970-01-01').TotalDays }
        }
    }
    Invoke-Case 'remove-user' {
        $key = Invoke-Guest @{ operation = 'key'; format = 'rsa' }
        Set-VmAccess @{ username = 'vmaccess-remove'; password = (New-TestPassword); ssh_key = $key.setting }
        Assert-Account 'vmaccess-remove' @{ keys = @($key.publicKey) }
        Set-VmAccess @{ remove_user = 'vmaccess-remove' }
        $null = Invoke-GuestCommand @'
if getent passwd vmaccess-remove; then exit 1; fi
test ! -e /home/vmaccess-remove
if test -f /etc/sudoers.d/waagent; then
    if grep -q '^vmaccess-remove ' /etc/sudoers.d/waagent; then exit 1; fi
fi
'@
    }
    Invoke-Case 'missing-credentials' {
        # The VM was password-provisioned, so OVF contains no fallback keys.
        Set-VmAccess @{ username = 'vmaccess-none' } @{} 'No password or ssh_key is specified'
        Set-VmAccess @{ username = 'vmaccess-none'; password = '' } @{} 'No password or ssh_key is specified'
        $null = Invoke-GuestCommand 'if getent passwd vmaccess-none; then exit 1; fi'
    }
    Invoke-Case 'provisioning-key-fallback' {
        $key = Invoke-Guest @{ operation = 'key'; format = 'rsa' }
        $null = Invoke-Guest @{ operation = 'provisioning_key'; username = 'vmaccess-fallback'; publicKey = $key.publicKey }
        Set-VmAccess @{ username = 'vmaccess-fallback' }
        Assert-Account 'vmaccess-fallback' @{ keys = @($key.publicKey); passwordless = $true }
    }
    Invoke-Case 'missing-username' {
        param([string] $Snapshot)
        Set-VmAccess @{ password = (New-TestPassword) }
        $accounts = Invoke-Guest @{ operation = 'unchanged_accounts'; snapshot = $Snapshot }
        if (@($accounts.backgroundSystemUsers).Count -or @($accounts.backgroundSystemGroups).Count) {
            Write-Step "Concurrent non-login system accounts: users=$($accounts.backgroundSystemUsers -join ','); groups=$($accounts.backgroundSystemGroups -join ',')"
        }
    }
    Invoke-Case 'invalid-settings' {
        Set-VmAccess @{ username = 'vmaccess-badssh2'; ssh_key = "---- BEGIN SSH2 PUBLIC KEY ----`ninvalid`n---- END SSH2 PUBLIC KEY ----" } @{} 'Failed to convert SSH2 key'
        Set-VmAccess @{ username = 'vmaccess-badcert'; ssh_key = "-----BEGIN CERTIFICATE-----`ninvalid`n-----END CERTIFICATE-----" } @{} 'Failed to generate public key file'
        Set-VmAccess @{ username = 'vmaccess-badexpiry'; password = (New-TestPassword); expiration = 'not-a-date' } @{} 'Failed to create the account'
        Set-VmAccess @{ username = 'root'; password = (New-TestPassword) } @{} 'system user'
        foreach ($option in @('reset_ssh', 'restore_backup_ssh', 'password')) {
            $settings = @{ remove_user = 'vmaccess-conflict' }
            $settings[$option] = if ($option -eq 'password') { New-TestPassword } else { $true }
            Set-VmAccess $settings @{} 'Cannot reset sshd_config and remove a user'
        }
        Set-VmAccess @{} @{ check_disk = $true; repair_disk = $true } 'Enable failed'
    }
    Invoke-Case 'ssh-recovery' {
        $null = Invoke-GuestCommand @'
mkdir -p /run/sshd
printf '\nInvalidVmAccessDirective yes\n' >> /etc/ssh/sshd_config
if /usr/sbin/sshd -t; then exit 1; fi
iptables -I INPUT 1 -p tcp -m tcp --dport 22 -j REJECT
iptables -I OUTPUT 1 -p tcp -m tcp --sport 22 -j DROP
'@
        Set-VmAccess @{ reset_ssh = $true }
        $null = Invoke-GuestCommand @'
/usr/sbin/sshd -t
if grep -q '^InvalidVmAccessDirective' /etc/ssh/sshd_config; then exit 1; fi
if iptables -C INPUT -p tcp -m tcp --dport 22 -j REJECT; then exit 1; fi
if iptables -C OUTPUT -p tcp -m tcp --sport 22 -j DROP; then exit 1; fi
iptables -C INPUT -p tcp -m tcp --dport 22 -j ACCEPT
mkdir -p /var/cache/vmaccess
printf '\n# vmaccess-restore-marker\n' >> /etc/ssh/sshd_config
cp -p /etc/ssh/sshd_config /var/cache/vmaccess/backup
printf '\n# changed-after-backup\n' >> /etc/ssh/sshd_config
'@
        Set-VmAccess @{ restore_backup_ssh = $true }
        $null = Invoke-GuestCommand @'
/usr/sbin/sshd -t
grep -q '^# vmaccess-restore-marker' /etc/ssh/sshd_config
if grep -q '^# changed-after-backup' /etc/ssh/sshd_config; then exit 1; fi
test ! -e /var/cache/vmaccess/backup
printf '\nInvalidVmAccessDirective yes\n' >> /etc/ssh/sshd_config
'@
        Set-VmAccess @{ restore_backup_ssh = $true }
        $null = Invoke-GuestCommand '/usr/sbin/sshd -t'
    }
}

function Build-VmAccess {
    $repo = Split-Path -Parent $PSScriptRoot
    $staging = Join-Path $script:PrivateDirectory 'source'
    $null = New-Item -ItemType Directory -Path $staging
    try {
        foreach ($name in @('VMAccess', 'Utils', 'Makefile')) {
            Copy-Item -LiteralPath (Join-Path $repo $name) -Destination $staging -Recurse
        }
        # A Windows checkout may have CRLF shebangs. Normalize only the build copy.
        Get-ChildItem -LiteralPath $staging -Recurse -File |
            Where-Object { $_.Extension -in @('.py', '.sh') } |
            ForEach-Object {
                [IO.File]::WriteAllText($_.FullName, ([IO.File]::ReadAllText($_.FullName) -replace "`r`n", "`n"),
                    [Text.UTF8Encoding]::new($false))
            }
        $linuxRepo = Invoke-Native 'wsl.exe' @('-d', $WslDistribution, '--exec', 'wslpath', '-a', $staging) 'resolving Linux build path'
        $quoted = "'" + $linuxRepo.Replace("'", "'\''") + "'"
        $null = Invoke-Native 'wsl.exe' @('-d', $WslDistribution, '--exec', 'timeout', '--kill-after=10s', '1200s',
            'bash', '-lc', "cd $quoted && make init buildVMAccess") 'building VMAccess Linux extension package' -TimeoutSeconds 1230
        [xml] $manifest = Get-Content -LiteralPath (Join-Path $repo 'VMAccess\manifest.xml') -Raw
        $name = "VMAccessForLinux-$($manifest.ExtensionImage.Version).zip"
        $script:PackagePath = Join-Path $script:OutputDirectory $name
        Copy-Item -LiteralPath (Join-Path $staging "build\$name") -Destination $script:PackagePath
    }
    finally { Remove-Item -LiteralPath $staging -Recurse -Force }
    $script:PackageHash = (Get-FileHash -LiteralPath $script:PackagePath -Algorithm SHA256).Hash.ToLowerInvariant()
    Write-Step "Built $name; SHA256=$script:PackageHash"
    $guestPath = Join-Path $PSScriptRoot 'Test-VmAccessGuest.py'
    $linuxGuest = Invoke-Native 'wsl.exe' @('-d', $WslDistribution, '--exec', 'wslpath', '-a', $guestPath) 'resolving guest validation source'
    $null = Invoke-Native 'wsl.exe' @('-d', $WslDistribution, '--exec', 'python3', '-c',
        'import ast,sys; ast.parse(open(sys.argv[1]).read())', $linuxGuest) 'checking guest validation Python syntax'
}

function Start-Validation {
    $script:Patched = $false
    $script:CurrentCase = 'setup'
    $saved = $null
    if ($ResumeFrom) {
        $saved = Get-Content -LiteralPath $ResumeFrom -Raw | ConvertFrom-Json -AsHashtable
        $script:RunId = [guid]::Parse($saved.runCorrelationId).ToString()
    }
    if (-not $OutputDirectory) {
        $OutputDirectory = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) "VmAccessValidation\$([DateTime]::UtcNow.ToString('yyyyMMddTHHmmss'))-$($script:RunId.Substring(0,8))"
    }
    $script:OutputDirectory = [IO.Path]::GetFullPath($OutputDirectory)
    $script:PrivateDirectory = Join-Path $script:OutputDirectory "private-$([guid]::NewGuid().ToString('N'))"
    $null = New-Item -ItemType Directory -Path $script:OutputDirectory, $script:PrivateDirectory -Force
    # Results and private build staging must not be readable by other users.
    foreach ($directory in @($script:OutputDirectory, $script:PrivateDirectory)) {
        $acl = [Security.AccessControl.DirectorySecurity]::new()
        $acl.SetAccessRuleProtection($true, $false)
        $identity = [Security.Principal.WindowsIdentity]::GetCurrent().User
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($identity, 'FullControl',
            'ContainerInherit,ObjectInherit', 'None', 'Allow'))
        Set-Acl -LiteralPath $directory -AclObject $acl
    }
    $script:TracePath = Join-Path $script:OutputDirectory 'trace.log'
    $failure = $null
    try {
        Write-Step "Results directory: $script:OutputDirectory"
        $knownCases = @('password-reset', 'key-formats', 'key-rotation', 'password-and-key', 'sudo-preservation',
            'expiration', 'remove-user', 'missing-credentials', 'provisioning-key-fallback', 'missing-username',
            'invalid-settings', 'ssh-recovery')
        foreach ($case in $TestCase) { if ($case -notin $knownCases) { throw "Unknown test case: $case" } }
        Build-VmAccess
        if ($ValidateOnly) { Write-Step 'Local validation passed; no Azure resources created.'; return }
        $accountArgs = @('account', 'show')
        if ($SubscriptionId) { $accountArgs += @('--subscription', $SubscriptionId) }
        $script:Account = Invoke-Az $accountArgs 'reading Azure login'
        $cloud = Invoke-Az @('cloud', 'show') 'reading ARM endpoint'
        $script:ArmBase = $cloud.endpoints.resourceManager.TrimEnd('/')
        if ($saved -and $saved.subscription -ne $script:Account.id) { throw 'Resume subscription does not match the selected subscription.' }
        $script:Group = "rg-vmaccess-validation-$($script:RunId.Substring(0,8))"
        $script:GroupId = "/subscriptions/$($script:Account.id)/resourceGroups/$script:Group"
        $script:VmId = "$script:GroupId/providers/Microsoft.Compute/virtualMachines/vmaccess-validation"
        Write-Step "Billable test resources: subscription=$($script:Account.id); resourceGroup=$script:Group; region=$Region"
        Write-JsonFile (Join-Path $script:OutputDirectory 'resources.json') @{
            subscription = $script:Account.id; resourceGroup = $script:Group; vmId = $script:VmId; runCorrelationId = $script:RunId
        }
        if ($saved) {
            if ($saved.resourceGroup -ne $script:Group -or $saved.vmId -ne $script:VmId) { throw 'Resume resource names do not match the harness run ID.' }
            $group = (Invoke-Arm GET "$script:GroupId`?api-version=2022-09-01").Body
            if ($group.tags.RunId -ne $script:RunId) { throw 'Resume resource group ownership tag does not match.' }
            if ($group.location -ne $Region) { throw 'Resume region does not match; supply the original -Region.' }
            $script:VmCreated = $true
        }
        else {
            $group = Invoke-Arm GET "$script:GroupId`?api-version=2022-09-01" -AllowFailure
            if ($group.StatusCode -eq 200) { throw "Resource group $script:Group already exists; refusing to claim ownership." }
            if ($group.StatusCode -ne 404) { throw "Resource group existence check failed: HTTP $($group.StatusCode); refusing creation." }
            $null = Invoke-Arm PUT "$script:GroupId`?api-version=2022-09-01" @{
                location = $Region; tags = @{ Purpose = 'VmAccessLocalValidation'; RunId = $script:RunId }
            }
        }
        $script:GroupCreated = $true
        $script:StorageName = "vaval$($script:RunId.Replace('-','').Substring(0,18))"
        if (-not $saved) {
        Deploy-Template 'storage' @(@{
            type = 'Microsoft.Storage/storageAccounts'; apiVersion = '2023-01-01'
            name = $script:StorageName; location = $Region; kind = 'StorageV2'; sku = @{ name = 'Standard_LRS' }
            properties = @{
                allowSharedKeyAccess = $false; allowBlobPublicAccess = $false
                defaultToOAuthAuthentication = $true; supportsHttpsTrafficOnly = $true; minimumTlsVersion = 'TLS1_2'
            }
        })
        $token = Get-ArmToken
        $part = $token.Split('.')[1].Replace('-', '+').Replace('_', '/')
        $part = $part.PadRight([int]([math]::Ceiling($part.Length / 4) * 4), '=')
        $claims = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($part)) | ConvertFrom-Json -AsHashtable
        $storageId = "$script:GroupId/providers/Microsoft.Storage/storageAccounts/$script:StorageName"
        $null = Set-ArmResource "$storageId/providers/Microsoft.Authorization/roleAssignments/$([guid]::NewGuid())?api-version=2022-04-01" @{
            properties = @{
                roleDefinitionId = "/subscriptions/$($script:Account.id)/providers/Microsoft.Authorization/roleDefinitions/ba92f5b4-2d11-453d-a403-e96b0029c9fe"
                principalId = $claims.oid
                principalType = if ($script:Account.user.type -eq 'user') { 'User' } else { 'ServicePrincipal' }
            }
        }
        $null = Invoke-Storage @('container', 'create', '--name', 'validation', '--public-access', 'off') 'creating private blob container'
        }
        Send-Blob $script:PackagePath 'vmaccess.zip'
        Send-Blob (Join-Path $PSScriptRoot 'Test-VmAccessGuest.py') 'Test-VmAccessGuest.py'
        $script:GuestUri = New-BlobSas 'Test-VmAccessGuest.py'
        $packageUri = New-BlobSas 'vmaccess.zip'
        if (-not $saved) {
        Deploy-Template 'network' @(@{
            type = 'Microsoft.Network/virtualNetworks'; apiVersion = '2024-05-01'; name = 'validation-vnet'; location = $Region
            properties = @{
                addressSpace = @{ addressPrefixes = @('10.78.0.0/16') }
                subnets = @(@{ name = 'validation'; properties = @{ addressPrefix = '10.78.0.0/24'; defaultOutboundAccess = $false } })
            }
        }, @{
            type = 'Microsoft.Network/publicIPAddresses'; apiVersion = '2024-05-01'; name = 'validation-ip'; location = $Region
            sku = @{ name = 'Standard' }; properties = @{ publicIPAllocationMethod = 'Static' }
        }, @{
            type = 'Microsoft.Network/networkSecurityGroups'; apiVersion = '2024-05-01'; name = 'validation-nsg'; location = $Region
            properties = @{ securityRules = @() }
        }, @{
            type = 'Microsoft.Network/networkInterfaces'; apiVersion = '2024-05-01'; name = 'validation-nic'; location = $Region
            dependsOn = @(
                "[resourceId('Microsoft.Network/virtualNetworks','validation-vnet')]"
                "[resourceId('Microsoft.Network/publicIPAddresses','validation-ip')]"
                "[resourceId('Microsoft.Network/networkSecurityGroups','validation-nsg')]"
            )
            properties = @{
                networkSecurityGroup = @{ id = "[resourceId('Microsoft.Network/networkSecurityGroups','validation-nsg')]" }
                ipConfigurations = @(@{ name = 'primary'; properties = @{
                    privateIPAllocationMethod = 'Dynamic'
                    subnet = @{ id = "[resourceId('Microsoft.Network/virtualNetworks/subnets','validation-vnet','validation')]" }
                    publicIPAddress = @{ id = "[resourceId('Microsoft.Network/publicIPAddresses','validation-ip')]" }
                } })
            }
        })
        Deploy-Template 'vm' @(@{
            type = 'Microsoft.Compute/virtualMachines'; apiVersion = '2024-07-01'; name = 'vmaccess-validation'; location = $Region
            properties = @{
                hardwareProfile = @{ vmSize = $VmSize }
                osProfile = @{
                    computerName = 'vmaccess-validation'; adminUsername = 'validationadmin'
                    adminPassword = "[parameters('adminPassword')]"
                    linuxConfiguration = @{ disablePasswordAuthentication = $false; provisionVMAgent = $true }
                }
                storageProfile = @{
                    imageReference = @{ publisher = 'Canonical'; offer = '0001-com-ubuntu-server-jammy'; sku = '22_04-lts-gen2'; version = 'latest' }
                    osDisk = @{ createOption = 'FromImage'; managedDisk = @{ storageAccountType = 'Premium_LRS' } }
                }
                networkProfile = @{ networkInterfaces = @(@{ id = "$script:GroupId/providers/Microsoft.Network/networkInterfaces/validation-nic" }) }
                securityProfile = @{ securityType = 'Standard' }
            }
        }) @{ adminPassword = @{ type = 'secureString' } } @{ adminPassword = @{ value = (New-TestPassword) } }
        $script:VmCreated = $true
        Write-Step 'Installing published VMAccess with an innocuous empty-settings operation.'
        Set-VmAccess @{}
        }
        $null = Invoke-Guest @{ operation = 'install'; packageUri = $packageUri; sha256 = $script:PackageHash }
        $script:Patched = $true
        Set-VmAccess @{}
        Invoke-Suite
        Save-GuestLogs 'completed'
        if (@($script:Results | Where-Object { $_.status -eq 'Failed' }).Count) { throw 'One or more VMAccess scenarios failed; see results.json and diagnostic archives.' }
        if ($script:Results.Count -eq 0) { throw 'No tests executed.' }
        Write-Step "ALL $($script:Results.Count) SELECTED TESTS PASSED."
    }
    catch {
        $failure = $_
        Write-Step "VALIDATION FAILED: $($_.Exception.Message)"
        if ($script:VmCreated) {
            try { Save-GuestLogs 'harness-failure' }
            catch { $script:DiagnosticsFailed = $true; Write-Step "LOG COLLECTION FAILED: $($_.Exception.Message). Resources retained." }
        }
    }
    finally {
        try { Write-JsonFile (Join-Path $script:OutputDirectory 'results.json') @($script:Results) }
        catch { Write-Step "RESULTS WRITE FAILED: $($_.Exception.Message)" }
        if ($script:GroupCreated -and -not $KeepResources -and -not $script:DiagnosticsFailed) {
            $previousDeadline = $script:OperationDeadline
            $script:OperationDeadline = Get-OperationDeadline 1200
            try {
                Write-Step "Deleting owned resource group $script:Group."
                $group = (Invoke-Arm GET "$script:GroupId`?api-version=2022-09-01").Body
                if ($group.tags.RunId -ne $script:RunId) { throw 'Resource group ownership tag does not match; refusing deletion.' }
                $response = Invoke-Arm DELETE "$script:GroupId`?api-version=2022-09-01"
                do {
                    Wait-Operation 15
                    Write-Step 'Waiting for resource group deletion.'
                    $response = Invoke-Arm GET "$script:GroupId`?api-version=2022-09-01" -AllowFailure
                    if ($response.StatusCode -notin @(200, 404)) { throw "Unexpected group deletion response: $($response.StatusCode)" }
                } while ($response.StatusCode -ne 404)
                Write-Step 'Resource group deletion verified.'
            }
            catch {
                Write-Step "CLEANUP FAILED: $($_.Exception.Message)"
                if (-not $failure) { $failure = $_ }
            }
            finally { $script:OperationDeadline = $previousDeadline }
        }
        elseif ($script:GroupCreated) { Write-Step "Resources retained: $script:Group" }
        try { Remove-PrivateArguments }
        catch {
            Write-Step "LOCAL CLEANUP FAILED: $($_.Exception.Message)"
            if (-not $failure) { throw }
        }
        Write-Step "Results directory: $script:OutputDirectory"
    }
    if ($failure) { throw $failure }
}

if ($MyInvocation.InvocationName -ne '.') {
    $parameters = @{}
    foreach ($entry in $PSBoundParameters.GetEnumerator()) {
        $parameters[$entry.Key] = if ($entry.Value -is [switch]) { [bool]$entry.Value } else { $entry.Value }
    }
    $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(($parameters | ConvertTo-Json -Compress)))
    $path = $PSCommandPath.Replace("'", "''")
    $source = @"
`$ErrorActionPreference = 'Stop'
try {
    `$parameters = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('$encoded')) | ConvertFrom-Json -AsHashtable
    . '$path' @parameters
    `$script:Deadline = [DateTime]::new($($script:Deadline.Ticks), [DateTimeKind]::Utc)
    `$script:OperationDeadline = `$script:Deadline
    Start-Validation
}
catch { Write-Error `$_ -ErrorAction Continue; exit 1 }
"@
    Invoke-ValidationWatchdog $source -TimeoutSeconds (Get-RemainingSeconds $script:Deadline)
}
