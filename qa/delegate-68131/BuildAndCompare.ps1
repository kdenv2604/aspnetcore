#requires -Version 7.3
param(
    [Parameter(Mandatory)][string]$Source,
    [Parameter(Mandatory)][string]$Tools,
    [Parameter(Mandatory)][string]$RunnerTemp,
    [int]$RepeatCount = 100
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$baseRevision = 'dd9a9a582f3f53921960402adb1bb6bc5bf8948e'
$testRelative = 'src/Servers/HttpSys/test/FunctionalTests/DelegateTests.cs'
$project = 'src/Servers/HttpSys/test/FunctionalTests/Microsoft.AspNetCore.Server.HttpSys.FunctionalTests.csproj'
$assembly = 'Microsoft.AspNetCore.Server.HttpSys.FunctionalTests.dll'
$Source = (Resolve-Path -LiteralPath $Source).ProviderPath
$Tools = (Resolve-Path -LiteralPath $Tools).ProviderPath
$RunnerTemp = (Resolve-Path -LiteralPath $RunnerTemp).ProviderPath
$toolManifest = Get-Content -Raw -LiteralPath (Join-Path $Tools 'manifest.json') | ConvertFrom-Json
foreach ($file in $toolManifest.files) {
    $target = [IO.Path]::GetFullPath((Join-Path $Tools $file.path))
    if ([IO.Path]::GetDirectoryName($target) -cne $Tools -or
        (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash.ToLowerInvariant() -cne $file.sha256) {
        throw "QA input changed or escaped its directory: $($file.path)"
    }
}
$bundleRoot = Join-Path $RunnerTemp 'delegate68131-input-bundles'
$outputRoot = Join-Path $RunnerTemp 'delegate68131-evidence'
$buildLogs = Join-Path $RunnerTemp 'delegate68131-buildlogs'
foreach ($directory in @($bundleRoot, $buildLogs)) {
    if (Test-Path -LiteralPath $directory) { throw "Refusing to reuse $directory" }
    New-Item -ItemType Directory -Path $directory | Out-Null
}
$revision = (git -C $Source rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or $revision -cne $baseRevision) { throw 'Wrong baseline revision' }
if (git -C $Source status --porcelain) { throw 'Baseline worktree is dirty' }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (!$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'The Windows Server runner must execute as Administrator'
}
$os = Get-CimInstance Win32_OperatingSystem
$provenance = [ordered]@{
    sourceRevision = $revision; os = $os.Caption; build = $os.BuildNumber
    processArchitecture = [Runtime.InteropServices.RuntimeInformation]::ProcessArchitecture.ToString()
    freeMemoryGiB = [Math]::Round($os.FreePhysicalMemory / 1MB, 2)
    repeatCount = $RepeatCount; targetTest = 'DelegateTests.DelegateAfterReceiverRestart'
}
$provenance | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $buildLogs 'provenance.json') -Encoding utf8
$testPath = Join-Path $Source $testRelative
$originalText = [IO.File]::ReadAllText($testPath)
$originalNormalized = $originalText.Replace("`r`n", "`n")
$candidate = [IO.File]::ReadAllText((Join-Path $Tools 'DelegateTests.cs')).Replace("`r`n", "`n")
$expectedOriginal = [IO.File]::ReadAllText((Join-Path $Tools 'DelegateTests.before.cs')).Replace("`r`n", "`n")
if ($originalNormalized -cne $expectedOriginal) { throw 'Original test source differs from the approved snapshot' }
$env:NUGET_PACKAGES = Join-Path $Source '.packages'
$env:DOTNET_CLI_TELEMETRY_OPTOUT = '1'
$env:DOTNET_NOLOGO = '1'

function Build-Test([string]$Variant) {
    $buildArgs = @(
        '-BuildManaged', '-NoBuildNative', '-NoBuildNodeJS', '-NoBuildJava',
        '-NoBuildInstallers', '-Configuration', 'Release', '-Projects', $project,
        '/m:4', '/p:RunQuarantinedTests=true', '/p:UseVSTestRunner=true'
    )
    $buildParams = @{
        BuildManaged = $true
        NoBuildNative = $true
        NoBuildNodeJS = $true
        NoBuildJava = $true
        NoBuildInstallers = $true
        Configuration = 'Release'
        Projects = $project
    }
    $msbuildArgs = @('/m:4', '/p:RunQuarantinedTests=true', '/p:UseVSTestRunner=true')
    @{ program = (Get-Command pwsh).Source; argv = @('-NoProfile', '-NonInteractive', '-File', (Join-Path $Source 'eng/build.ps1')) + $buildArgs; cwd = $Source } |
        ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $buildLogs "$Variant-command.json") -Encoding utf8
    Push-Location $Source
    try {
        & (Join-Path $Source 'eng/build.ps1') @buildParams @msbuildArgs 2>&1 |
            Tee-Object -FilePath (Join-Path $buildLogs "$Variant-build.log") | Out-Host
        if ($LASTEXITCODE -ne 0) { throw "$Variant build failed with $LASTEXITCODE" }
    } finally { Pop-Location }
    $root = Join-Path $Source 'artifacts/bin/Microsoft.AspNetCore.Server.HttpSys.FunctionalTests/Release'
    $outputs = @(Get-ChildItem -LiteralPath $root -Recurse -File -Filter $assembly |
        Where-Object {
            $_.FullName -notmatch '[\\/](ref|refint|publish)[\\/]' -and
            (Test-Path -LiteralPath (Join-Path $_.DirectoryName 'Microsoft.AspNetCore.Server.HttpSys.FunctionalTests.runtimeconfig.json'))
        })
    if ($outputs.Count -ne 1) { throw "Expected one built test assembly, found $($outputs.Count)" }
    $destination = Join-Path $bundleRoot $Variant
    Copy-Item -LiteralPath $outputs[0].DirectoryName -Destination $destination -Recurse
    return (Join-Path $destination $assembly)
}

# Save full dependency bundles before the incremental rebuild can replace them.
$before = Build-Test 'before'
if ($originalText.Contains("`r`n")) { $candidate = $candidate.Replace("`n", "`r`n") }
[IO.File]::WriteAllText($testPath, $candidate, [Text.UTF8Encoding]::new($false))
$changed = @(git -C $Source diff --name-only)
if ($changed.Count -ne 1 -or $changed[0] -cne $testRelative) { throw 'Unexpected source changes' }
git -C $Source diff -- $testRelative |
    Set-Content -LiteralPath (Join-Path $buildLogs 'actual-test-change.patch') -Encoding utf8
$after = Build-Test 'after'
$adapter = Split-Path -Parent $before
$adapterFiles = @(Get-ChildItem -LiteralPath $adapter -Recurse -File -Filter '*testadapter.dll' |
    Where-Object Name -Match 'xunit')
if ($adapterFiles.Count -eq 0) { throw 'The original built test output lacks the xUnit VSTest adapter; no tests launched' }
$dotnet = Join-Path $Source '.dotnet/dotnet.exe'
$vstest = Join-Path $Source '.dotnet/sdk/10.0.116/vstest.console.dll'
foreach ($path in @($dotnet, $vstest, $before, $after)) {
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) { throw "Missing required input: $path" }
}
$driver = Join-Path $Tools 'RunDelegateComparison.py'
$driverArgs = @(
    '--dotnet', $dotnet, '--vstest', $vstest, '--before', $before, '--after', $after,
    '--adapter-path', $adapter, '--output-root', $outputRoot, '--repeat-count', "$RepeatCount",
    '--budget-seconds', '3600', '--process-seconds', '180'
)
foreach ($phase in @('prepare', 'smoke', 'repeat')) {
    & python -I -B $driver --phase $phase --plan @driverArgs |
        Set-Content -LiteralPath (Join-Path $buildLogs "$phase-plan.json") -Encoding utf8
    if ($LASTEXITCODE -ne 0) { throw "$phase plan failed" }
    & python -I -B $driver --phase $phase @driverArgs
    $code = $LASTEXITCODE
    $summaryPath = Join-Path $outputRoot "$phase/summary.json"
    if (!(Test-Path -LiteralPath $summaryPath)) { throw "$phase produced no summary" }
    $summary = Get-Content -Raw -LiteralPath $summaryPath | ConvertFrom-Json
    if ($code -eq 2 -or !$summary.complete) { throw "$phase did not complete: $($summary.reason)" }
    if ($phase -ne 'prepare' -and ($summary.including_smoke_counts.after.fail -gt 0 -or
        $summary.including_smoke_counts.after.skip -gt 0 -or $summary.including_smoke_counts.after.infra -gt 0)) {
        throw "$phase observed a failure, skip, or infrastructure error after the fix"
    }
    # Exit 1 can mean the original test failed while the fixed test passed.
    # Preserve that evidence for signature review instead of treating it as a runner failure.
    if ($code -notin @(0, 1)) { throw "$phase exited with $code" }
}
