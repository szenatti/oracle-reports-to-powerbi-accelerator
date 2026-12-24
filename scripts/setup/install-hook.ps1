$ErrorActionPreference = 'Stop'

$repoRoot = (git rev-parse --show-toplevel).Trim()
if ($LASTEXITCODE -ne 0 -or -not $repoRoot) {
    throw 'Run this installer from a Git working tree.'
}
$hookPath = (git -C $repoRoot rev-parse --git-path hooks/pre-commit).Trim()
if ($LASTEXITCODE -ne 0 -or -not $hookPath) {
    throw 'Unable to resolve the repository hook path.'
}
if (-not [System.IO.Path]::IsPathRooted($hookPath)) {
    $hookPath = Join-Path $repoRoot $hookPath
}
$hookDirectory = [System.IO.Path]::GetFullPath((Split-Path -Parent $hookPath))

# core.hooksPath can point to a folder shared by every repository on the computer. The hook
# runs a script from this repository, so installing it there would block commits everywhere.
$gitFolder = (git -C $repoRoot rev-parse --git-common-dir).Trim()
if (-not [System.IO.Path]::IsPathRooted($gitFolder)) {
    $gitFolder = Join-Path $repoRoot $gitFolder
}
$separator = [System.IO.Path]::DirectorySeparatorChar
$comparison = [System.StringComparison]::OrdinalIgnoreCase
$inside = @($repoRoot, $gitFolder) | Where-Object {
    $owner = [System.IO.Path]::GetFullPath($_).TrimEnd($separator) + $separator
    ($hookDirectory.TrimEnd($separator) + $separator).StartsWith($owner, $comparison)
}
if (-not $inside) {
    throw ("Git's core.hooksPath setting puts hooks in a folder outside this repository: " +
        "$hookDirectory. Nothing was installed, because the hook would then run in your other " +
        "repositories. To use this repository's own hooks folder, for this clone only, run: " +
        "git config --local core.hooksPath `"$gitFolder/hooks`" and run this script again. " +
        "Your shared hooks will not run in this clone.")
}
[System.IO.Directory]::CreateDirectory($hookDirectory) | Out-Null

$action = 'Installed'
if (Test-Path -LiteralPath $hookPath) {
    if (-not (Select-String -LiteralPath $hookPath -SimpleMatch 'ora2pbi-pre-commit' -Quiet)) {
        throw "Refusing to overwrite an existing pre-commit hook: $hookPath"
    }
    $action = 'Updated'
}

$content = @'
#!/bin/sh
# ora2pbi-pre-commit
set -eu
repo_root="$(git rev-parse --show-toplevel)"
# Prefer the project environment; macOS and many Linux systems have no "python".
for candidate in "$repo_root/.venv/bin/python" "$repo_root/.venv/Scripts/python.exe" python3 python; do
  # The Windows Store "python3" alias exists but cannot run scripts, so check that it runs.
  if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c "import sys" >/dev/null 2>&1; then
    exec "$candidate" "$repo_root/scripts/security/pre_commit.py"
  fi
done
printf '%s\n' "ora2pbi pre-commit check needs Python 3; run the bootstrap script in scripts/setup first." >&2
exit 2
'@
$content = ($content -replace "`r`n", "`n") + "`n"
if ($action -eq 'Updated' -and [System.IO.File]::ReadAllText($hookPath) -ceq $content) {
    Write-Output 'ora2pbi protection hook is already installed.'
    exit 0
}
[System.IO.File]::WriteAllText(
    $hookPath,
    $content,
    [System.Text.UTF8Encoding]::new($false)
)
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
    & chmod +x $hookPath
    if ($LASTEXITCODE -ne 0) {
        Remove-Item -LiteralPath $hookPath -Force
        throw 'Unable to mark the installed hook executable.'
    }
}
Write-Output "$action ora2pbi protection hook in $hookPath"
