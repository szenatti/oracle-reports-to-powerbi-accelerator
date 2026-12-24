"""Repository safety checks for customer data, local hooks and MCP configuration."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ora2pbi.config import load_migration_config
from ora2pbi.protection import SECRET_ASSIGNMENT, customer_path_problem


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str


@dataclass(frozen=True)
class VerifyResult:
    checks: tuple[Check, ...]

    @property
    def passed(self) -> bool:
        return all(check.passed for check in self.checks)

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "checks": [asdict(check) for check in self.checks],
        }


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _git_path(root: Path, path: str) -> Path | None:
    result = _git(root, "rev-parse", "--git-path", path)
    if result.returncode:
        return None
    location = Path(result.stdout.strip())
    return location if location.is_absolute() else root / location


def _is_ignored(root: Path, candidate: str) -> bool:
    result = _git(root, "check-ignore", "-q", "--no-index", candidate)
    return result.returncode == 0


def _tracked(root: Path, *args: str) -> list[str] | None:
    result = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", *args],
        capture_output=True,
        check=False,
    )
    if result.returncode:
        return None
    return [
        item.decode("utf-8", errors="surrogateescape")
        for item in result.stdout.split(b"\0")
        if item
    ]


def _migration_config_check(root: Path) -> Check:
    candidate = root / "config" / "migration.yaml"
    if not candidate.exists():
        candidate = root / "config" / "migration.example.yaml"
    try:
        load_migration_config(candidate)
    except (OSError, ValueError):
        return Check("migration_configuration", False, "Migration configuration is invalid")
    return Check("migration_configuration", True, "Migration configuration validates")


def _is_empty_git_placeholder(root: Path, relative_path: str) -> bool:
    if Path(relative_path).name != ".gitkeep":
        return False
    result = _git(root, "cat-file", "-s", f":{relative_path}")
    return result.returncode == 0 and result.stdout.strip() == "0"


def _tracked_customer_path_check(root: Path) -> Check:
    tracked = _tracked(root, "--", "input/", "output/")
    if tracked is None:
        return Check("tracked_customer_paths", False, "Unable to inspect Git index")
    unsafe = [path for path in tracked if not _is_empty_git_placeholder(root, path)]
    return Check(
        "tracked_customer_paths",
        not unsafe,
        "No tracked customer files" if not unsafe else f"Tracked customer paths: {len(unsafe)}",
    )


def _tracked_configuration_check(root: Path) -> Check:
    tracked = _tracked(root)
    if tracked is None:
        return Check("tracked_customer_configuration", False, "Unable to inspect Git index")
    unsafe = [
        path
        for path in tracked
        if Path(path).name == ".env"
        or Path(path).name.startswith(".env.")
        or (
            path.startswith("config/")
            and path.endswith((".yaml", ".yml"))
            and not path.endswith(".example.yaml")
        )
    ]
    return Check(
        "tracked_customer_configuration",
        not unsafe,
        "No tracked local configuration"
        if not unsafe
        else f"Tracked local configuration paths: {len(unsafe)}",
    )


def _tracked_file_types_check(root: Path) -> Check:
    tracked = _tracked(root)
    if tracked is None:
        return Check("tracked_file_types", False, "Unable to inspect Git index")
    unsafe = [path for path in tracked if customer_path_problem(path) is not None]
    return Check(
        "tracked_file_types",
        not unsafe,
        "No customer-type files outside examples/"
        if not unsafe
        else f"Tracked customer-type files outside examples/: {len(unsafe)}",
    )


_MCP_FILES = (".mcp.json", ".mcp.local.json", ".vscode/mcp.json", ".github/mcp.json")
_SECRET_KEY = re.compile(
    r"(?i)password|passwd|pwd|secret|token|api[_-]?key|authorization|cookie|credential"
    r"|connection[_-]?string"
)
_PLACEHOLDER_VALUE = re.compile(r"\$\{|\{\{|YOUR_|PLACEHOLDER|REPLACE_ME")
_BEARER = re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9+/=._~-]{8,}")


def _mcp_configuration_check(root: Path) -> Check:
    files = [root / name for name in _MCP_FILES]
    found = False
    for path in files:
        if not path.is_file():
            continue
        found = True
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return Check("mcp_secret_scan", False, "Invalid MCP JSON configuration")
        if _contains_literal_secret(data):
            return Check("mcp_secret_scan", False, "Potential literal secret in MCP configuration")
    return Check(
        "mcp_secret_scan",
        True,
        "MCP configuration checked" if found else "No MCP configuration files found",
    )


def _contains_literal_secret(value: Any, key: str = "") -> bool:
    if isinstance(value, dict):
        return any(_contains_literal_secret(item, str(name)) for name, item in value.items())
    if isinstance(value, list):
        return any(_contains_literal_secret(item, key) for item in value)
    if not isinstance(value, str):
        return False
    if _SECRET_KEY.search(key):
        return bool(value.strip()) and _PLACEHOLDER_VALUE.search(value) is None
    return bool(SECRET_ASSIGNMENT.search(value) or _BEARER.search(value))


def _hook_check(root: Path) -> Check:
    hook_path = _git_path(root, "hooks/pre-commit")
    if hook_path is None:
        return Check("pre_commit_hook", False, "Unable to resolve repository hook path")
    if not hook_path.is_file():
        return Check("pre_commit_hook", False, "Hook is not installed")
    try:
        hook_text = hook_path.read_text(encoding="utf-8")
    except OSError:
        return Check("pre_commit_hook", False, "Hook cannot be read")
    if "ora2pbi-pre-commit" not in hook_text:
        return Check("pre_commit_hook", False, "Unrecognised pre-commit hook")
    commands = [line for line in hook_text.splitlines() if not line.lstrip().startswith("#")]
    if not any("scripts/security/pre_commit.py" in line for line in commands):
        return Check("pre_commit_hook", False, "The hook does not run the protection check")
    if os.name != "nt" and not os.access(hook_path, os.X_OK):
        return Check("pre_commit_hook", False, "The hook is not executable, so Git ignores it")
    return Check("pre_commit_hook", True, "Protection hook is installed")


def exposed_to_git(workspace: Path) -> bool:
    """Return whether a workspace is in a Git repository that would track customer files."""
    folder = next((item for item in (workspace, *workspace.parents) if item.is_dir()), None)
    if folder is None or shutil.which("git") is None:
        return False
    if _git(folder, "rev-parse", "--is-inside-work-tree").returncode:
        return False
    return not all(
        _is_ignored(folder, str(workspace / name))
        for name in ("input/oracle-reports/canary.xml", "output/inventory/canary.csv")
    )


def _ignore_check(root: Path) -> Check:
    if not (root / ".gitignore").is_file():
        return Check("ignore_rules", False, "Missing .gitignore")
    ignored = all(
        _is_ignored(root, path)
        for path in (
            "input/security-canary.xml",
            "output/security-canary.csv",
            "config/migration.yaml",
            ".env",
        )
    )
    placeholders_trackable = all(
        not _is_ignored(root, path) for path in ("input/.gitkeep", "output/.gitkeep")
    )
    passed = ignored and placeholders_trackable
    detail = "Customer paths ignored; placeholders remain trackable"
    if not passed:
        detail = "Ignore rules do not match the required customer-data boundary"
    return Check("ignore_rules", passed, detail)


def verify_repository(root: Path) -> VerifyResult:
    root = root.resolve()
    return VerifyResult(
        checks=(
            _hook_check(root),
            _ignore_check(root),
            _tracked_customer_path_check(root),
            _tracked_configuration_check(root),
            _tracked_file_types_check(root),
            _mcp_configuration_check(root),
            _migration_config_check(root),
        ),
    )
