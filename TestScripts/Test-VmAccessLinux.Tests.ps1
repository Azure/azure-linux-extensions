#requires -Version 7.3
$ErrorActionPreference = 'Stop'
$harness = Join-Path $PSScriptRoot 'Test-VmAccessLinux.ps1'
$testDirectory = Join-Path ([IO.Path]::GetTempPath()) "vmaccess-timeout-tests-$([guid]::NewGuid())"
$null = New-Item -ItemType Directory -Path $testDirectory
$passed = 0

function Assert-True([bool] $Condition, [string] $Message) {
    if (-not $Condition) { throw $Message }
}

function Assert-Throws([scriptblock] $Body, [string] $Pattern) {
    try { & $Body }
    catch {
        if ($_.Exception.Message -notmatch $Pattern) { throw }
        return
    }
    throw "Expected an exception matching: $Pattern"
}

function Test-Check([string] $Name, [scriptblock] $Body) {
    & {
        . $harness
        $script:PrivateDirectory = $testDirectory
        & $Body
    }
    $script:passed++
    Write-Host "PASS $Name"
}

try {
    Test-Check 'operation deadline never extends its parent' {
        $script:OperationDeadline = [DateTime]::UtcNow.AddSeconds(30)
        Assert-True ((Get-OperationDeadline 300) -eq $script:OperationDeadline) 'Extended parent budget'
        Assert-True ((Get-OperationDeadline 5) -lt $script:OperationDeadline) 'Ignored shorter budget'
    }
    Test-Check 'expired global deadline prevents new work' {
        $script:Deadline = [DateTime]::UtcNow.AddSeconds(-1)
        Assert-Throws { Get-RemainingSeconds } 'deadline'
        Assert-Throws { Invoke-Native 'not-a-command' @() 'expired operation' } 'deadline'
    }
    Test-Check 'native output is preserved' {
        $output = Invoke-Native (Join-Path $PSHOME 'pwsh.exe') @('-NoProfile', '-Command', "'expected output'") 'output test' 10
        Assert-True ($output -eq 'expected output') 'Lost native output'
    }
    Test-Check 'native commands work without a temporary argument directory' {
        $script:PrivateDirectory = Join-Path $testDirectory 'missing-native-directory'
        Assert-True (-not (Test-Path -LiteralPath $script:PrivateDirectory)) 'Missing-directory fixture already exists'
        $output = Invoke-Native (Join-Path $PSHOME 'pwsh.exe') @('-NoProfile', '-Command', "'no temporary arguments'") 'missing directory regression' 10
        Assert-True ($output -eq 'no temporary arguments') 'Native call still depends on temporary files'
        Assert-True (-not (Test-Path -LiteralPath $script:PrivateDirectory)) 'Native call recreated a temporary argument directory'
    }
    Test-Check 'standard-input transport preserves large Unicode and quoted argument arrays' {
        $echoPath = Join-Path $testDirectory 'echo-arguments.ps1'
        [IO.File]::WriteAllText($echoPath, '[Console]::Out.Write((ConvertTo-Json -InputObject @($args) -Compress))')
        $arguments = @('', 'two words', 'a"b', "c'd", "line1`nline2", 'D:\space here\trailing\',
            ("unicode-" + [char]0x03a9 + ('x' * 10000)))
        try {
            $output = Invoke-Native (Join-Path $PSHOME 'pwsh.exe') (@('-NoProfile', '-File', $echoPath) + $arguments) 'argument round trip' 15
            $actual = @(ConvertFrom-Json $output)
            Assert-True ($actual.Count -eq $arguments.Count) 'Argument count changed'
            for ($index = 0; $index -lt $arguments.Count; $index++) {
                Assert-True ($actual[$index] -ceq $arguments[$index]) "Argument $index changed"
            }
        }
        finally { Remove-Item -LiteralPath $echoPath }
    }
    Test-Check 'native programs receive EOF rather than invocation JSON on stdin' {
        $output = Invoke-Native (Join-Path $PSHOME 'pwsh.exe') @('-NoProfile', '-Command',
            "if ([Console]::In.ReadToEnd().Length -ne 0) { exit 9 }; 'stdin closed'") 'stdin isolation' 10
        Assert-True ($output -eq 'stdin closed') 'Invocation JSON leaked to the native program'
    }
    Test-Check 'native exit failures propagate' {
        Assert-Throws {
            Invoke-Native (Join-Path $PSHOME 'pwsh.exe') @('-NoProfile', '-Command', 'exit 7') 'failure test' 10
        } 'Native exit code 7'
    }
    Test-Check 'multiline Azure CLI errors retain retry codes but omit debug credentials' {
        $fakeAz = Join-Path $testDirectory 'az.cmd'
        [IO.File]::WriteAllText($fakeAz, "@echo off`r`necho ERROR: upload failed 1>&2`r`necho ErrorCode:AuthorizationPermissionMismatch 1>&2`r`necho DEBUG: credentials-must-not-leak 1>&2`r`nexit /b 1`r`n")
        $oldPath = $env:PATH
        $env:PATH = "$testDirectory;$oldPath"
        try {
            try { Invoke-Native 'az' @() 'multiline error' 10; throw 'Missing CLI failure' }
            catch {
                Assert-True ($_.Exception.Message -match 'AuthorizationPermissionMismatch') 'Lost retryable error code'
                Assert-True ($_.Exception.Message -notmatch 'credentials-must-not-leak') 'Leaked debug output'
            }
        }
        finally {
            $env:PATH = $oldPath
            Remove-Item -LiteralPath $fakeAz
        }
    }
    Test-Check 'native timeout kills descendants within budget' {
        $pidPath = Join-Path $testDirectory 'descendant.pid'
        $escaped = $pidPath.Replace("'", "''")
        $command = "`$child = Start-Process '$PSHOME\pwsh.exe' -ArgumentList '-NoProfile','-Command','Start-Sleep 60' -PassThru -NoNewWindow; [IO.File]::WriteAllText('$escaped', [string]`$child.Id); Start-Sleep 60"
        $watch = [Diagnostics.Stopwatch]::StartNew()
        try {
            Assert-Throws {
                Invoke-Native (Join-Path $PSHOME 'pwsh.exe') @('-NoProfile', '-Command', $command) 'hanging process' 3
            } 'Timeout: hanging process'
            Assert-True ($watch.Elapsed.TotalSeconds -lt 10) 'Native timeout exceeded tolerance'
            Assert-True (Test-Path -LiteralPath $pidPath) 'Descendant did not start'
            $childId = [int](Get-Content -LiteralPath $pidPath)
            Assert-True ($null -eq (Get-Process -Id $childId -ErrorAction SilentlyContinue)) 'Descendant survived timeout'
        }
        finally {
            if (Test-Path -LiteralPath $pidPath) {
                $childId = [int](Get-Content -LiteralPath $pidPath)
                if (Get-Process -Id $childId -ErrorAction SilentlyContinue) { Stop-Process -Id $childId -Force }
                Remove-Item -LiteralPath $pidPath
            }
        }
    }
    Test-Check 'native timeout honors a shorter parent deadline' {
        $script:OperationDeadline = [DateTime]::UtcNow.AddSeconds(2)
        $watch = [Diagnostics.Stopwatch]::StartNew()
        Assert-Throws {
            Invoke-Native (Join-Path $PSHOME 'pwsh.exe') @('-NoProfile', '-Command', 'Start-Sleep 60') 'parent budget' 60
        } 'Timeout: parent budget|deadline'
        Assert-True ($watch.Elapsed.TotalSeconds -lt 6) 'Ignored parent budget'
    }
    Test-Check 'ARM HTTP timeout uses remaining budget' {
        $script:ArmBase = 'https://management.azure.com'
        $script:OperationDeadline = [DateTime]::UtcNow.AddSeconds(20)
        function Get-ArmToken { 'test-token' }
        function Invoke-HttpRequest {
            param($TimeoutSeconds)
            Assert-True ($TimeoutSeconds -gt 0 -and $TimeoutSeconds -le 20) 'HTTP timeout exceeded remaining budget'
            @{ StatusCode = 200; Headers = @{}; Content = '{}' }
        }
        $null = Invoke-Arm GET '/test'
    }
    Test-Check 'timed-out ARM reads retry at most twice and preserve parent budgets' {
        $script:ArmBase = 'https://management.azure.com'
        $script:OperationDeadline = [DateTime]::UtcNow.AddSeconds(30)
        $original = $script:OperationDeadline
        $script:ReadCalls = 0
        $script:RetryWaits = 0
        $script:RequestIds = [Collections.Generic.List[string]]::new()
        function Get-ArmToken { 'test-token' }
        function Invoke-HttpRequest {
            param($Headers, $TimeoutSeconds)
            Assert-True ($TimeoutSeconds -gt 0 -and $TimeoutSeconds -le 30) 'Retry exceeded parent budget'
            $script:RequestIds.Add($Headers['x-ms-client-request-id'])
            $script:ReadCalls++
            if ($script:ReadCalls -eq 1) { throw [TimeoutException]::new('HTTP timed out') }
            if ($script:ReadCalls -eq 2) {
                throw [Exception]::new('HTTP task failed', [Threading.Tasks.TaskCanceledException]::new('HTTP canceled'))
            }
            @{ StatusCode = 200; Headers = @{}; Content = '{"status":"Succeeded"}' }
        }
        function Wait-Operation {
            param($Seconds)
            Assert-True ($Seconds -eq 5) 'Unexpected retry delay'
            $script:RetryWaits++
        }
        $result = Invoke-Arm GET '/test'
        Assert-True ($result.Body.status -eq 'Succeeded') 'Read did not recover'
        Assert-True ($script:ReadCalls -eq 3 -and $script:RetryWaits -eq 2) 'Wrong retry limit'
        Assert-True (@($script:RequestIds | Select-Object -Unique).Count -eq 3) 'Request IDs were reused'
        Assert-True ($script:OperationDeadline -eq $original) 'Read budget leaked'
    }
    Test-Check 'ARM reads fail explicitly after exhausting timeout retries' {
        $script:ArmBase = 'https://management.azure.com'
        $original = $script:OperationDeadline
        $script:ReadCalls = 0
        function Get-ArmToken { 'test-token' }
        function Invoke-HttpRequest {
            $script:ReadCalls++
            throw [TimeoutException]::new('persistent HTTP timeout')
        }
        function Wait-Operation { }
        Assert-Throws { Invoke-Arm GET '/test' -AllowFailure } 'persistent HTTP timeout'
        Assert-True ($script:ReadCalls -eq 3) 'Persistent failure was not bounded to three attempts'
        Assert-True ($script:OperationDeadline -eq $original) 'Failed read budget leaked'
    }
    Test-Check 'ARM retry delays cannot exceed a short parent deadline' {
        $script:ArmBase = 'https://management.azure.com'
        $script:OperationDeadline = [DateTime]::UtcNow.AddSeconds(2)
        $script:ReadCalls = 0
        function Get-ArmToken { 'test-token' }
        function Invoke-HttpRequest {
            $script:ReadCalls++
            throw [TimeoutException]::new('HTTP timeout')
        }
        $watch = [Diagnostics.Stopwatch]::StartNew()
        Assert-Throws { Invoke-Arm GET '/test' } 'deadline'
        Assert-True ($script:ReadCalls -eq 1) 'Retried after the parent budget elapsed'
        Assert-True ($watch.Elapsed.TotalSeconds -lt 5) 'Retry delay exceeded parent deadline'
    }
    Test-Check 'ARM mutations and non-timeout errors are never replayed' {
        $script:ArmBase = 'https://management.azure.com'
        function Get-ArmToken { 'test-token' }
        foreach ($method in @('PUT', 'DELETE')) {
            $script:HttpCalls = 0
            function Invoke-HttpRequest {
                $script:HttpCalls++
                throw [TimeoutException]::new('mutation timed out')
            }
            Assert-Throws { Invoke-Arm $method '/test' } 'mutation timed out'
            Assert-True ($script:HttpCalls -eq 1) 'Mutation was replayed'
        }
        $script:HttpCalls = 0
        function Invoke-HttpRequest {
            $script:HttpCalls++
            throw [Net.Http.HttpRequestException]::new('certificate validation failed')
        }
        Assert-Throws { Invoke-Arm GET '/test' } 'certificate validation failed'
        Assert-True ($script:HttpCalls -eq 1) 'Non-timeout error was retried'
    }
    Test-Check 'ARM token refresh uses actual UTC expiry with a safety margin' {
        $script:ExpectedExpiry = [DateTimeOffset]::UtcNow.AddMinutes(20).ToUnixTimeSeconds()
        $script:TokenCalls = 0
        function Invoke-Az {
            $script:TokenCalls++
            @{ accessToken = 'test-token'; expires_on = $script:ExpectedExpiry }
        }
        Assert-True ((Get-ArmToken) -eq 'test-token') 'Token missing'
        Assert-True ($script:TokenExpiry -eq [DateTimeOffset]::FromUnixTimeSeconds($script:ExpectedExpiry).UtcDateTime.AddMinutes(-5)) 'Ignored actual token expiry'
        $null = Get-ArmToken
        Assert-True ($script:TokenCalls -eq 1) 'Valid token was not cached'
        $script:TokenExpiry = [DateTime]::MinValue
        $null = Get-ArmToken
        Assert-True ($script:TokenCalls -eq 2) 'Expired token was reused'
    }
    Test-Check 'legacy token expiry is supported and missing expiry fails explicitly' {
        function Invoke-Az { @{ accessToken = 'test-token'; expiresOn = [DateTimeOffset]::Now.AddMinutes(20).ToString('o') } }
        $null = Get-ArmToken
        Assert-True ($script:TokenExpiry -gt [DateTime]::UtcNow) 'Legacy token expiry failed'
        $script:TokenExpiry = [DateTime]::MinValue
        function Invoke-Az { @{ accessToken = 'test-token' } }
        Assert-Throws { Get-ArmToken } 'did not return an ARM token expiry'
    }
    Test-Check 'HTTP response stalls are bounded, not just connection establishment' {
        $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
        $listener.Start()
        $watch = [Diagnostics.Stopwatch]::StartNew()
        try {
            $port = $listener.LocalEndpoint.Port
            Assert-Throws {
                Invoke-HttpRequest GET "http://127.0.0.1:$port/" @{} -TimeoutSeconds 2
            } 'timed out|canceled|Timeout'
            Assert-True ($watch.Elapsed.TotalSeconds -lt 6) 'HTTP response stall exceeded timeout'
        }
        finally { $listener.Stop() }
    }
    Test-Check 'stalled ARM polling expires and restores parent deadline' {
        $original = $script:OperationDeadline
        function Invoke-Arm { @{ StatusCode = 202; Headers = @{ 'Azure-AsyncOperation' = @('/poll') }; Body = @{ status = 'InProgress' } } }
        $watch = [Diagnostics.Stopwatch]::StartNew()
        Assert-Throws { Set-ArmResource '/test' @{} -TimeoutSeconds 2 } 'deadline'
        Assert-True ($watch.Elapsed.TotalSeconds -lt 5) 'ARM sleep overran budget'
        Assert-True ($script:OperationDeadline -eq $original) 'ARM deadline leaked'
    }
    Test-Check 'successful and expected-failure ARM operations remain supported' {
        function Invoke-Arm { @{ StatusCode = 200; Headers = @{}; Body = @{ properties = @{ provisioningState = 'Succeeded' } } } }
        $resource = Set-ArmResource '/test' @{}
        Assert-True ($resource.properties.provisioningState -eq 'Succeeded') 'Lost successful resource'
        function Invoke-Arm { @{ StatusCode = 400; Headers = @{}; Body = @{ error = 'expected failure' } } }
        $null = Set-ArmResource '/test' @{} -ExpectedFailure 'expected failure'
    }
    Test-Check 'storage retries share a bounded budget and restore the parent' {
        $script:OperationDeadline = [DateTime]::UtcNow.AddSeconds(2)
        $original = $script:OperationDeadline
        function Invoke-Az {
            param($Arguments, $Activity, $TimeoutSeconds)
            Assert-True ($TimeoutSeconds -eq 180) 'Wrong storage attempt timeout'
            throw '403 AuthorizationPermissionMismatch'
        }
        $watch = [Diagnostics.Stopwatch]::StartNew()
        Assert-Throws { Invoke-Storage @('container', 'create') 'storage test' } 'deadline'
        Assert-True ($watch.Elapsed.TotalSeconds -lt 5) 'Storage backoff exceeded parent budget'
        Assert-True ($script:OperationDeadline -eq $original) 'Storage deadline leaked'
    }
    Test-Check 'non-RBAC storage errors fail immediately' {
        function Invoke-Az { throw 'invalid storage request' }
        Assert-Throws { Invoke-Storage @('blob', 'upload') 'invalid request' } 'invalid storage request'
    }
    Test-Check 'guest work has a Linux process-group timeout' {
        $script:GuestUri = 'https://example.invalid/guest.py'
        function Set-Extension {
            param($Name, $Publisher, $Type, $Version, $Protected)
            Assert-True ($Protected.commandToExecute -match 'timeout --signal=TERM --kill-after=30s 600s python3') 'Guest watchdog missing'
            $payload = $Protected.commandToExecute.Split("'")[1]
            $script:GuestRequest = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($payload)) | ConvertFrom-Json
        }
        function Invoke-Arm {
            @{ Body = @{ properties = @{ instanceView = @{ statuses = @(@{
                message = $script:GuestRequest.marker + '{"stdout":"ok"}'
            }) } } } }
        }
        $result = Invoke-Guest @{ operation = 'command'; command = 'true' }
        Assert-True ($result.stdout -eq 'ok') 'Guest marker parsing changed'
    }
    Test-Check 'guest shell commands normalize Windows newlines' {
        function Invoke-Guest { param($Request) @{ stdout = $Request.command } }
        $command = Invoke-GuestCommand "if true; then`r`n    true`r`nfi"
        Assert-True ($command -eq "if true; then`n    true`nfi") 'Windows newlines reached Bash'
    }
    Test-Check 'missing username checks the owned baseline before restoration' {
        $TestCase = @('missing-username')
        $script:OutputDirectory = $testDirectory
        $script:AccountOperations = [Collections.Generic.List[string]]::new()
        function Set-VmAccess {
            param($Settings)
            Assert-True (-not $Settings.ContainsKey('username')) 'Missing-username scenario supplied a username'
            Assert-True ($Settings.ContainsKey('password')) 'Missing-username scenario omitted credentials'
            $script:AccountOperations.Add('extension')
        }
        function Invoke-Guest {
            param($Request)
            $script:AccountOperations.Add($Request.operation)
            switch ($Request.operation) {
                'snapshot' { return @{ snapshot = 'owned-baseline' } }
                'unchanged_accounts' {
                    Assert-True ($Request.snapshot -eq 'owned-baseline') 'Lost the pre-operation account baseline'
                    return @{ backgroundSystemUsers = @('clamav'); backgroundSystemGroups = @('clamav') }
                }
                'restore' { return @{} }
                default { throw "Unexpected guest operation: $($Request.operation)" }
            }
        }
        try {
            Invoke-Suite
            Assert-True (($script:AccountOperations -join ',') -eq 'snapshot,extension,unchanged_accounts,restore') 'Account validation did not precede restoration'
            Assert-True ($script:Results.Count -eq 1 -and $script:Results[0].status -eq 'Passed') 'Missing-username check did not pass'
        }
        finally { Remove-Item -LiteralPath (Join-Path $testDirectory 'results.json') -ErrorAction SilentlyContinue }
    }
    Test-Check 'all SSH recovery commands parse with Bash' {
        $script:ParsedCommands = 0
        function Invoke-Case {
            param($Name, $Body)
            if ($Name -eq 'ssh-recovery') { & $Body }
        }
        function Set-VmAccess { }
        function Invoke-Guest {
            param($Request)
            $null = Invoke-Native 'wsl.exe' @('-d', 'Ubuntu', '--exec', 'timeout', '--kill-after=2s', '10s',
                'bash', '-n', '-c', $Request.command) 'SSH recovery Bash syntax' 20
            $script:ParsedCommands++
            @{ stdout = '' }
        }
        Invoke-Suite
        Assert-True ($script:ParsedCommands -eq 4) 'Did not check every SSH recovery command'
    }
    Test-Check 'watchdog propagates successful and failing workers' {
        Invoke-ValidationWatchdog 'exit 0' 10
        Assert-Throws { Invoke-ValidationWatchdog 'exit 9' 10 } 'exit 9'
    }
    Test-Check 'SSH configuration assertion consumes stdout under pipefail' {
        function Invoke-Case {
            param($Name, $Body)
            if ($Name -eq 'password-reset') { & $Body }
        }
        function Set-VmAccess { }
        function Assert-Account { }
        function Invoke-GuestCommand {
            param($Command)
            $producer = '/usr/sbin/sshd() { if [ "$1" = "-T" ]; then printf "%s\n" "passwordauthentication yes"; seq 1 100000; fi; }; '
            $null = Invoke-Native 'wsl.exe' @('-d', 'Ubuntu', '--exec', 'timeout', '--kill-after=2s', '10s',
                'bash', '-euo', 'pipefail', '-c', ($producer + $Command)) 'SSH pipeline regression' 20
        }
        Invoke-Suite
    }
    Test-Check 'watchdog bounds the entire worker including local operations' {
        $watch = [Diagnostics.Stopwatch]::StartNew()
        Assert-Throws { Invoke-ValidationWatchdog 'Start-Sleep 60' 2 } 'watchdog timed out'
        Assert-True ($watch.Elapsed.TotalSeconds -lt 6) 'Watchdog failed to stop worker'
    }
    Test-Check 'watchdog bounds silent local operations before the overall deadline' {
        $watch = [Diagnostics.Stopwatch]::StartNew()
        Assert-Throws { Invoke-ValidationWatchdog 'Start-Sleep 60' 30 -IdleTimeoutSeconds 2 } 'made no progress'
        Assert-True ($watch.Elapsed.TotalSeconds -lt 6) 'Idle watchdog failed to stop worker'
    }
    Test-Check 'private argument cleanup tolerates an already removed directory' {
        $script:PrivateDirectory = Join-Path $testDirectory 'private-cleanup'
        $null = New-Item -ItemType Directory -Path $script:PrivateDirectory
        [IO.File]::WriteAllText((Join-Path $script:PrivateDirectory 'arguments.json'), '{}')
        Remove-PrivateArguments
        Assert-True (-not (Test-Path -LiteralPath $script:PrivateDirectory)) 'Private arguments survived cleanup'
        Remove-PrivateArguments
    }
    Test-Check 'build staging is a private child of the results directory' {
        $OutputDirectory = Join-Path $testDirectory 'staging-location'
        $ValidateOnly = $true
        function Build-VmAccess {
            Assert-True ((Split-Path -Parent $script:PrivateDirectory) -eq $script:OutputDirectory) 'Build staging still depends on system Temp'
            Assert-True (Test-Path -LiteralPath $script:PrivateDirectory -PathType Container) 'Build staging was not created'
            $script:StagingDirectorySeen = $script:PrivateDirectory
        }
        Start-Validation
        Assert-True (-not (Test-Path -LiteralPath $script:StagingDirectorySeen)) 'Build staging survived cleanup'
    }
    Test-Check 'private cleanup never recursively deletes unexpected subdirectories' {
        $script:PrivateDirectory = Join-Path $testDirectory 'private-with-child'
        $child = Join-Path $script:PrivateDirectory 'unexpected'
        $null = New-Item -ItemType Directory -Path $child -Force
        Assert-Throws { Remove-PrivateArguments } '.'
        Assert-True (Test-Path -LiteralPath $child) 'Unexpected subdirectory was deleted'
    }
    Test-Check 'local cleanup errors are logged without masking the original failure' {
        $OutputDirectory = Join-Path $testDirectory 'primary-failure'
        function Build-VmAccess { throw 'primary validation failure' }
        function Remove-PrivateArguments { throw 'secondary local cleanup failure' }
        try {
            Assert-Throws { Start-Validation } 'primary validation failure'
            $trace = Get-Content -LiteralPath (Join-Path $OutputDirectory 'trace.log') -Raw
            Assert-True ($trace -match 'LOCAL CLEANUP FAILED: secondary local cleanup failure') 'Cleanup failure was hidden'
        }
        finally {
            if (Test-Path -LiteralPath $script:PrivateDirectory) {
                Remove-Item -LiteralPath $script:PrivateDirectory -Recurse -Force
            }
        }
    }
    Assert-True (@(Get-ChildItem -LiteralPath $testDirectory -File).Count -eq 0) 'Temporary arguments leaked'
    Write-Host "ALL $passed TIMEOUT TESTS PASSED."
}
finally {
    Remove-Item -LiteralPath $testDirectory -Recurse -Force
}
