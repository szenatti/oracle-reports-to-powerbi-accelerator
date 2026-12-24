from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ora2pbi.cli import INPUT_DIRECTORIES, OUTPUT_DIRECTORIES, app
from ora2pbi.protection import content_problem
from ora2pbi.security import exposed_to_git, verify_repository
from ora2pbi.security_hook import MAX_FILE_BYTES, inspect, staged_paths

ROOT = Path(__file__).resolve().parents[1]
CLI = CliRunner()


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _temporary_repository(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "--quiet")
    _git(root, "config", "user.name", "Synthetic Test")
    _git(root, "config", "user.email", "synthetic@example.invalid")
    shutil.copyfile(ROOT / ".gitignore", root / ".gitignore")
    shutil.copyfile(ROOT / ".mcp.json", root / ".mcp.json")
    shutil.copytree(ROOT / "config", root / "config")
    shutil.copytree(ROOT / "src", root / "src")
    shutil.copytree(ROOT / "scripts" / "security", root / "scripts" / "security")
    (root / "input" / "oracle-reports").mkdir(parents=True)
    (root / "input" / "oracle-reports" / ".gitkeep").touch()
    (root / "output" / "migration-reports").mkdir(parents=True)
    (root / "output" / "migration-reports" / ".gitkeep").touch()
    _git(root, "add", ".")
    _git(root, "commit", "--quiet", "-m", "Synthetic test fixture")
    return root


def _install(root: Path, installer: Path) -> None:
    if installer.suffix == ".ps1":
        pwsh = shutil.which("pwsh")
        if not pwsh:
            pytest.skip("PowerShell is not installed")
        command = [pwsh, "-NoLogo", "-NoProfile", "-File", str(installer)]
    else:
        command = ["sh", str(installer)]
    subprocess.run(command, cwd=root, check=True, capture_output=True, text=True)


@pytest.mark.parametrize(
    "installer",
    [
        ROOT / "scripts" / "setup" / "install-hook.sh",
        ROOT / "scripts" / "setup" / "install-hook.ps1",
    ],
)
def test_installers_and_verification_only_touch_temporary_repositories(
    tmp_path: Path, installer: Path
) -> None:
    root = _temporary_repository(tmp_path)
    _install(root, installer)

    result = verify_repository(root)

    assert result.passed


def test_hook_blocks_force_staged_customer_files_in_temporary_repository(
    tmp_path: Path,
) -> None:
    root = _temporary_repository(tmp_path)
    _install(root, ROOT / "scripts" / "setup" / "install-hook.sh")
    staged_files = {
        "input/oracle-reports/synthetic-customer.xml": "<synthetic/>",
        "output/inventory/synthetic.csv": "synthetic,value\n",
        "docs/synthetic.xml": "<synthetic/>",
        "docs/synthetic.rdl": "<Report/>",
        "docs/synthetic.tmdl": "table T\n",
        ".env.local": "SYNTHETIC_VALUE=placeholder\n",
        ".env.example": "SYNTHETIC_VALUE=placeholder\n",
        "config/migration.yaml": "version: 1\n",
        "docs/private-key-marker.txt": "-----BEGIN ENCRYPTED " + "PRIVATE" + " KEY-----\n",
    }
    for relative_path, content in staged_files.items():
        file_path = root / relative_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
    large_file = root / "docs" / "oversized-synthetic.txt"
    large_file.write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    _git(root, "add", "--force", *staged_files, "docs/oversized-synthetic.txt")

    hook_path = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--git-path", "hooks/pre-commit"],
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()
    result = subprocess.run(
        ["sh", str(root / hook_path)], cwd=root, capture_output=True, text=True, check=False
    )

    assert result.returncode == 1
    assert "customer workspace files must not be committed" in result.stderr
    assert "customer-type file is outside examples/" in result.stderr
    assert "docs/synthetic.rdl: customer-type file is outside examples/" in result.stderr
    assert "docs/synthetic.tmdl: customer-type file is outside examples/" in result.stderr
    assert "local environment files must not be committed" in result.stderr
    assert ".env.example: local environment files must not be committed" in result.stderr
    assert "local decision configuration must not be committed" in result.stderr
    assert "docs/oversized-synthetic.txt: file exceeds 10 MiB" in result.stderr
    assert "docs/private-key-marker.txt: possible secret pattern detected" in result.stderr


_REJECTED_FILES = [
    ("exports/schema.sql", "SELECT 1 FROM dual;\n", "not expected here"),
    ("notes/RPT-0001.crd.json", "{}\n", "not expected here"),
    ("notes/migration-SYNTHETIC.md", "# Synthetic\n", "not expected here"),
    ("notes/screen.png", "synthetic", "not expected here"),
    ("notes/web.jsp", "synthetic", "customer-type file"),
    ("notes/bundle.zip", "synthetic", "customer-type file"),
    ("notes/template.pbit", "synthetic", "sensitive customer"),
    ("config/migration.yml", "version: 1\n", "local decision configuration"),
    ("examples/oracle-reports/real.xml", '<report name="PAYROLL"/>', "must be synthetic"),
    ("docs/a.md", "Pass" + 'word = "synth!etic#1"\n', "possible secret"),
    ("docs/b.md", "Data Source=db;User Id=app;Pass" + "word=ab1!;\n", "possible secret"),
    ("docs/c.md", "CREATE USER app IDENTIFIED " + "BY synth3tic;\n", "possible secret"),
    ("docs/d.md", "CONNECT app/" + "synth3tic@db\n", "possible secret"),
    ("docs/f.md", "CREATE USER app\n  IDENTIFIED " + "BY synth3tic;\n", "possible secret"),
    ("docs/g.md", "connect sys/" + "synth3tic as sysdba\n", "possible secret"),
    ("docs/h.md", "sqlplus -s app/" + "synth3tic@db\n", "possible secret"),
    ("docs/e.md", "gh" + "p_" + "a1" * 18 + "\n", "possible secret"),
]


def test_customer_files_and_secrets_are_rejected_by_hook_rules_and_ci_guard(
    tmp_path: Path,
) -> None:
    root = _temporary_repository(tmp_path)
    guard = [sys.executable, "-S", str(root / "scripts" / "security" / "customer_data_guard.py")]
    clean = subprocess.run(guard, cwd=root, capture_output=True, text=True, check=False)
    for path, content, _ in _REJECTED_FILES:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _git(root, "add", "--force", path)

    staged = inspect(root, staged_paths(root))
    tracked = subprocess.run(guard, cwd=root, capture_output=True, text=True, check=False)

    assert clean.returncode == 0, clean.stderr
    assert tracked.returncode == 1 and all(problem in tracked.stderr for problem in staged)
    assert len(staged) == len(_REJECTED_FILES)
    for path, _, message in _REJECTED_FILES:
        assert any(item.startswith(f"{path}: ") and message in item for item in staged), path


def test_documentation_about_credentials_is_not_mistaken_for_a_secret() -> None:
    for text in (
        "sqlplus /nolog",
        "CONNECT user@service",
        "CREATE USER app IDENTIFIED BY <password>",
        'CREATE USER app IDENTIFIED BY "<password>"',
        "CREATE USER app IDENTIFIED BY &app_password",
        "connect app/<password>@db",
        "sqlplus app/${ORACLE_PASSWORD}@db",
        'Data Source=db;User Id=app;Password=${ORACLE_PASSWORD}',
        "The token: a short-lived value",
    ):
        assert content_problem("docs/guide.md", text.encode()) is None, text


def test_secrets_are_found_in_utf_16_files_and_crafted_files_are_searched_quickly() -> None:
    secret = "pass" + "word=synthetic0123456789"
    assert content_problem("docs/guide.md", secret.encode("utf-16")) is not None

    started = time.perf_counter()
    for text in ("uid=a;", "create user ", "grant ", "eyJ-", "password"):
        content_problem("docs/guide.md", (text * (240_000 // len(text))).encode())
    assert time.perf_counter() - started < 10


@pytest.mark.parametrize(
    "installer",
    [
        ROOT / "scripts" / "setup" / "install-hook.sh",
        ROOT / "scripts" / "setup" / "install-hook.ps1",
    ],
)
def test_installers_refuse_a_hooks_folder_shared_with_other_repositories(
    tmp_path: Path, installer: Path
) -> None:
    root = _temporary_repository(tmp_path)
    shared = tmp_path / "shared-hooks"
    shared.mkdir()
    _git(root, "config", "core.hooksPath", str(shared))

    with pytest.raises(subprocess.CalledProcessError) as refused:
        _install(root, installer)

    assert "core.hooksPath" in refused.value.stderr
    assert not list(shared.iterdir())


def test_verify_rejects_hooks_that_do_not_protect(tmp_path: Path) -> None:
    root = _temporary_repository(tmp_path)
    _install(root, ROOT / "scripts" / "setup" / "install-hook.sh")
    hook = root / ".git" / "hooks" / "pre-commit"
    assert verify_repository(root).passed

    if os.name != "nt":
        hook.chmod(0o644)
        assert not verify_repository(root).passed
        hook.chmod(0o755)
    hook.write_text("#!/bin/sh\n# ora2pbi-pre-commit\nexit 0\n", encoding="utf-8")

    assert not verify_repository(root).passed


def test_precommit_entrypoint_needs_no_installed_packages(tmp_path: Path) -> None:
    root = _temporary_repository(tmp_path)
    script = root / "scripts" / "security" / "pre_commit.py"

    result = subprocess.run(
        [sys.executable, "-S", str(script)],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0


@pytest.mark.skipif(os.name == "nt", reason="Builds a POSIX PATH without a python command")
def test_installer_refreshes_older_hooks_that_then_run_without_python(tmp_path: Path) -> None:
    root = _temporary_repository(tmp_path)
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(
        '#!/bin/sh\n# ora2pbi-pre-commit\npython "$(git rev-parse --show-toplevel)/x.py"\n',
        encoding="utf-8",
    )
    _install(root, ROOT / "scripts" / "setup" / "install-hook.sh")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "git").symlink_to(shutil.which("git") or "git")
    (tools / "python3").symlink_to(sys.executable)
    staged = root / "docs" / "synthetic.rdl"
    staged.parent.mkdir(exist_ok=True)
    staged.write_text("<Report/>", encoding="utf-8")
    _git(root, "add", "--force", "docs/synthetic.rdl")

    result = subprocess.run(
        [shutil.which("sh") or "sh", str(hook)],
        cwd=root,
        env={"PATH": str(tools), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert "python3 python" in hook.read_text(encoding="utf-8")
    assert result.returncode == 1
    assert "docs/synthetic.rdl: customer-type file is outside examples/" in result.stderr


def test_cli_uses_and_reports_external_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = _temporary_repository(tmp_path)
    _install(root, ROOT / "scripts" / "setup" / "install-hook.sh")
    workspace = tmp_path / "external-workspace"
    monkeypatch.setenv("ORA2PBI_WORKSPACE", str(workspace))
    monkeypatch.chdir(root)

    init_result = CLI.invoke(app, ["init"])

    assert init_result.exit_code == 0, init_result.output
    assert all((workspace / "input" / name / ".gitkeep").is_file() for name in INPUT_DIRECTORIES)
    assert all((workspace / "output" / name / ".gitkeep").is_file() for name in OUTPUT_DIRECTORIES)
    assert str(workspace) in init_result.output

    init_agent = CLI.invoke(app, ["init", "--format", "agent"])
    verify_result = CLI.invoke(app, ["security", "verify"])
    status_result = CLI.invoke(app, ["status"])

    assert init_agent.exit_code == 0, init_agent.output
    assert json.loads(init_agent.output)["workspace"] == str(workspace)
    assert verify_result.exit_code == 0, verify_result.output
    assert status_result.exit_code == 0, status_result.output
    assert str(workspace) in verify_result.output
    assert str(workspace) in status_result.output

    verify_agent = CLI.invoke(app, ["security", "verify", "--format", "agent"])
    status_agent = CLI.invoke(app, ["status", "--format", "agent"])

    assert verify_agent.exit_code == 0, verify_agent.output
    assert status_agent.exit_code == 0, status_agent.output
    assert json.loads(verify_agent.output)["workspace"] == str(workspace)
    assert json.loads(status_agent.output)["workspace"] == str(workspace)


def test_verify_scans_local_mcp_configuration(tmp_path: Path) -> None:
    root = _temporary_repository(tmp_path)
    (root / ".mcp.local.json").write_text("{ invalid json", encoding="utf-8")

    result = verify_repository(root)

    mcp_check = next(check for check in result.checks if check.name == "mcp_secret_scan")
    assert not mcp_check.passed


@pytest.mark.parametrize(
    ("value", "passed"),
    [("Bearer " + "synthetic0123456789", False), ("Bearer ${SYNTHETIC_TOKEN}", True)],
)
def test_verify_finds_literal_authorization_headers(
    tmp_path: Path, value: str, passed: bool
) -> None:
    root = _temporary_repository(tmp_path)
    server = {"type": "http", "url": "https://example.invalid", "headers": {"Authorization": value}}
    (root / ".mcp.local.json").write_text(
        json.dumps({"mcpServers": {"synthetic": server}}), encoding="utf-8"
    )

    checks = {check.name: check.passed for check in verify_repository(root).checks}

    assert checks["mcp_secret_scan"] is passed


def test_workspace_inside_another_repository_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _temporary_repository(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "--quiet")

    assert exposed_to_git(other / "workspace")
    assert not exposed_to_git(root)
    with monkeypatch.context() as patched:
        patched.setenv("PATH", "")
        assert not exposed_to_git(other / "workspace"), "doctor must still run without Git"
    (other / ".gitignore").write_text("workspace/\n", encoding="utf-8")
    assert not exposed_to_git(other / "workspace")
