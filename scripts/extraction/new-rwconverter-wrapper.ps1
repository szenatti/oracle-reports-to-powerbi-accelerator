# Creates a batch-mode wrapper for the rwconverter of an Oracle Reports 12c or later domain
# on Windows. Older releases have no domain: set ORA2PBI_RWCONVERTER to their converter.
# The Reports domain's rwconverter.bat starts the converter with "start", which returns at
# once and always reports success, so the generated extraction script refuses it. This
# wrapper repeats the domain file's set-up and runs rwconverter.exe directly.
# It never edits Oracle's files and fails with a message instead of guessing.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File scripts\extraction\new-rwconverter-wrapper.ps1
#        [-DomainHome <domain folder>] [-Destination <wrapper path>] [-Check]
# -Check only confirms that a usable Reports domain exists, writes nothing and exits with
# code 1 when none is found.
param(
    [string]$DomainHome,
    [switch]$Check,
    [string]$Destination = (Join-Path $env:LOCALAPPDATA 'ora2pbi\rwconverter-batch.bat')
)
$ErrorActionPreference = 'Stop'

# A converter chosen by the user, for example from an Oracle Reports release without a
# domain, is used as it is; -Check only confirms that it exists.
if ($Check -and -not $DomainHome -and $env:ORA2PBI_RWCONVERTER) {
    if (Test-Path -LiteralPath $env:ORA2PBI_RWCONVERTER -PathType Leaf) {
        Write-Output "Oracle Reports converter set by ORA2PBI_RWCONVERTER: $env:ORA2PBI_RWCONVERTER"
        exit 0
    }
    throw "ORA2PBI_RWCONVERTER is set, but $env:ORA2PBI_RWCONVERTER does not exist."
}

if ($DomainHome) {
    $domainBatch = Join-Path $DomainHome 'reports\bin\rwconverter.bat'
    if (-not (Test-Path -LiteralPath $domainBatch -PathType Leaf)) {
        throw "No reports\bin\rwconverter.bat under $DomainHome."
    }
} else {
    $roots = @($env:ORACLE_BASE, $env:MW_HOME, $env:ORACLE_HOME, 'C:\Oracle', 'D:\Oracle',
        'C:\app', 'D:\app', 'C:\Program Files\Oracle') |
        Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Container) }
    $patterns = @(
        'user_projects\domains\*\reports\bin\rwconverter.bat',
        '*\user_projects\domains\*\reports\bin\rwconverter.bat',
        '*\*\user_projects\domains\*\reports\bin\rwconverter.bat'
    )
    $found = foreach ($root in $roots) {
        foreach ($pattern in $patterns) {
            Get-ChildItem -Path (Join-Path $root $pattern) -ErrorAction SilentlyContinue
        }
    }
    $candidates = @($found | Sort-Object { $_.FullName.ToLowerInvariant() } -Unique)
    if ($candidates.Count -eq 0) {
        throw ("No configured Oracle Reports domain was found. Install and configure Oracle " +
            "Forms and Reports 12c or later with a Reports Tools component, or pass -DomainHome. " +
            "For an older release, set ORA2PBI_RWCONVERTER to its rwconverter. See " +
            "docs\rdf-extraction.md#which-oracle-reports-version for versions and for running " +
            "the extraction on another machine.")
    }
    if ($candidates.Count -gt 1) {
        $list = ($candidates | ForEach-Object { '  ' + $_.FullName }) -join [Environment]::NewLine
        throw ("More than one Reports domain was found; choose one with -DomainHome:" +
            [Environment]::NewLine + $list)
    }
    $domainBatch = $candidates[0].FullName
}

$text = Get-Content -LiteralPath $domainBatch -Raw
if ($text -match '\$\$domain_home\$\$') {
    throw "$domainBatch is an unconfigured template; configure the Reports domain first."
}
$domainValue = [regex]::Match($text, '(?im)^\s*set\s+DOMAIN_HOME=(.+?)\s*$').Groups[1].Value
$componentValue = [regex]::Match($text, '(?im)^\s*set\s+COMPONENT_NAME=(.+?)\s*$').Groups[1].Value
if (-not $domainValue -or -not $componentValue) {
    throw "Could not read DOMAIN_HOME and COMPONENT_NAME from $domainBatch."
}
$reportsBatch = Join-Path (Split-Path -Parent $domainBatch) 'reports.bat'
if (-not (Test-Path -LiteralPath $reportsBatch -PathType Leaf)) {
    throw "The domain has no reports\bin\reports.bat next to $domainBatch."
}
if ($Check) {
    Write-Output "Oracle Reports domain found: $domainBatch"
    exit 0
}

$wrapper = @(
    '@echo off',
    ('rem Batch-mode wrapper created by ora2pbi from ' + $domainBatch),
    'setlocal',
    "set DOMAIN_HOME=$domainValue",
    'call %DOMAIN_HOME%\reports\bin\reports.bat',
    "set COMPONENT_NAME=$componentValue",
    'set COMPONENT_CONFIG_PATH=%DOMAIN_HOME%\config\fmwconfig\components\ReportsToolsComponent\%COMPONENT_NAME%',
    'set REPORTS_INSTANCE=%COMPONENT_CONFIG_PATH%',
    'set CA_GPREFS=%COMPONENT_CONFIG_PATH%\tools\admin',
    'set CA_UPREFS=%COMPONENT_CONFIG_PATH%\tools\admin',
    'if not exist "%ORACLE_HOME%\bin\rwconverter.exe" (',
    '  echo rwconverter.exe was not found under ORACLE_HOME=%ORACLE_HOME% 1>&2',
    '  exit /b 9009',
    ')',
    '"%ORACLE_HOME%\bin\rwconverter.exe" %*',
    'exit /b %ERRORLEVEL%'
)
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Destination) | Out-Null
Set-Content -LiteralPath $Destination -Value $wrapper -Encoding ASCII
Write-Output "Created $Destination from $domainBatch"
Write-Output "Set ORA2PBI_RWCONVERTER to this path before running output\extraction\rwconverter.ps1."
