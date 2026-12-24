# One-step setup: Python environment, protection hook, RDL schema, workspace and checks.
# Safe to rerun. Works in Windows PowerShell 5.1 and PowerShell 7.
# Usage: powershell -ExecutionPolicy Bypass -File scripts\setup\bootstrap.ps1
$ErrorActionPreference = 'Stop'

function Write-Step([string]$Message) {
    Write-Output ''
    Write-Output "==> $Message"
}

# Windows PowerShell 5.1 can turn a native command's stderr into a terminating
# error, and uv reports progress on stderr, so native commands run with Continue.
function Invoke-Native([string]$File, [string[]]$Arguments) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $File @Arguments | Out-Host
        return $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previous
    }
}

function Invoke-Checked([string]$File, [string[]]$Arguments) {
    if ((Invoke-Native $File $Arguments) -ne 0) {
        throw "Command failed: $File $($Arguments -join ' ')"
    }
}

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw 'Missing prerequisite: git. Install Git from https://git-scm.com/downloads.'
}

# uv is installed by default with Astral's official installer when it is missing. Set
# ORA2PBI_NO_UV_INSTALL=1 to forbid that and install uv yourself.
function Add-UvToPath {
    $folders = @($env:UV_INSTALL_DIR, $env:XDG_BIN_HOME,
        (Join-Path $env:USERPROFILE '.local\bin'), (Join-Path $env:USERPROFILE '.cargo\bin'))
    foreach ($folder in $folders) {
        if ($folder -and (Test-Path -LiteralPath (Join-Path $folder 'uv.exe'))) {
            $env:Path = "$folder;$env:Path"
            return
        }
    }
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Add-UvToPath
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    $manual = 'Install uv from https://docs.astral.sh/uv/getting-started/installation/ and rerun.'
    if ($env:ORA2PBI_NO_UV_INSTALL) {
        throw "Missing prerequisite: uv. $manual"
    }
    Write-Step 'Installing uv with the official installer from https://astral.sh/uv'
    $installer = Join-Path ([System.IO.Path]::GetTempPath()) 'ora2pbi-uv-install.ps1'
    try {
        [Net.ServicePointManager]::SecurityProtocol = `
            [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri 'https://astral.sh/uv/install.ps1' -OutFile $installer -UseBasicParsing
    }
    catch {
        throw "Could not download the uv installer: $($_.Exception.Message) $manual"
    }
    try {
        $code = Invoke-Native 'powershell' @(
            '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $installer)
    }
    finally {
        Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
    }
    Add-UvToPath
    if ($code -ne 0 -or -not (Get-Command uv -ErrorAction SilentlyContinue)) {
        throw "The uv installer did not finish. $manual"
    }
    Write-Output 'uv is installed. Open a new terminal afterwards so that uv is on your PATH.'
}
$repoRoot = git rev-parse --show-toplevel
if ($LASTEXITCODE -ne 0 -or -not $repoRoot) {
    throw 'Run this script from a clone of the repository (git clone), not a downloaded ZIP.'
}
$repoRoot = $repoRoot.Trim()
Set-Location -LiteralPath $repoRoot

Write-Step 'Creating the Python 3.12 environment'
# uv sync downloads from the URLs recorded in uv.lock. Networks that allow only
# an organisation's package mirror (UV_DEFAULT_INDEX) need the locked versions
# installed through that index instead.
if ((Invoke-Native 'uv' @('sync', '--locked', '--extra', 'dev')) -ne 0) {
    Write-Warning 'uv sync failed; installing the locked versions through the configured package index.'
    $requirements = [System.IO.Path]::GetTempFileName()
    try {
        $venvPython = @('.venv/Scripts/python.exe', '.venv/bin/python') |
            Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
        if (-not $venvPython) {
            Invoke-Checked 'uv' @('venv', '--python', '3.12', '.venv')
        }
        Invoke-Checked 'uv' @(
            'export', '--quiet', '--frozen', '--extra', 'dev', '--no-hashes',
            '--no-emit-project', '--format', 'requirements-txt', '-o', $requirements
        )
        Invoke-Checked 'uv' @('pip', 'install', '--python', '.venv', '-r', $requirements)
        Invoke-Checked 'uv' @('pip', 'install', '--python', '.venv', '--no-deps', '-e', '.')
    }
    catch {
        throw ('Could not install the Python packages. If your network blocks ' +
            'files.pythonhosted.org, set UV_DEFAULT_INDEX to your organisation''s package ' +
            'mirror and rerun.')
    }
    finally {
        Remove-Item -LiteralPath $requirements -Force -ErrorAction SilentlyContinue
    }
}

Write-Step 'Installing the customer-data protection hook'
try {
    & (Join-Path $repoRoot 'scripts/setup/install-hook.ps1')
}
catch {
    throw "The protection hook was not installed. $($_.Exception.Message)"
}

Write-Step 'Downloading the RDL schema for local checks (optional)'
if ((Invoke-Native 'uv' @('run', '--no-sync', 'python', 'scripts/setup/fetch_rdl_schema.py')) -ne 0) {
    Write-Output 'Continuing without it; static checks will report the schema check as not run.'
}

Write-Step 'Downloading the Power BI project schemas for local checks (optional)'
if ((Invoke-Native 'uv' @('run', '--no-sync', 'python', 'scripts/setup/fetch_pbir_schemas.py')) -ne 0) {
    Write-Output 'Continuing without them; project checks will report the schema check as not run.'
}

Write-Step 'Creating the workspace folders and local configuration'
Invoke-Checked 'uv' @('run', '--no-sync', 'ora2pbi', 'init')

Write-Step 'Checking for Oracle Forms and Reports (needed to extract XML from .rdf files)'
$oracleCheck = Join-Path $repoRoot 'scripts/extraction/new-rwconverter-wrapper.ps1'
if ((Invoke-Native 'powershell' @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $oracleCheck, '-Check')) -ne 0) {
    Write-Warning ('No configured Oracle Reports converter was found (a Forms and Reports 12c or later domain, or ORA2PBI_RWCONVERTER). Install one before ' +
        'migrating .rdf reports, or extract their XML on another machine; see ' +
        'docs\rdf-extraction.md#install-oracle-forms-and-reports-first. Reports already ' +
        'exported as XML do not need it.')
}

Write-Step 'Checking the installation'
Invoke-Checked 'uv' @('run', '--no-sync', 'ora2pbi', 'doctor')
Invoke-Checked 'uv' @('run', '--no-sync', 'ora2pbi', 'security', 'verify')

Write-Output @'

Setup complete. Next steps:
  1. Optional: try the synthetic examples with  uv run ora2pbi init --examples
  2. Otherwise copy your Oracle Reports XML exports into input\oracle-reports\
     and your database catalogue export into input\database-schema\.
  3. In VS Code, open Copilot Chat, choose the migration-orchestrator agent and ask:
       Migrate my reports
'@
