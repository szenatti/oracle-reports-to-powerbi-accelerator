"""Checks for customer data, large files and secrets, on staged files or the whole index.

The pre-commit hook checks what is staged. The CI guard checks every tracked file with the
same rules, because contributors may not have the hook.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from ora2pbi.protection import content_problem, path_problem

MAX_FILE_BYTES = 10 * 1024 * 1024


def repository_root() -> Path:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise RuntimeError("Run the protection hook from a Git working tree")
    return Path(result.stdout.strip())


def _paths(root: Path, *arguments: str) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(root), *arguments, "-z"], capture_output=True, check=False
    )
    if result.returncode:
        raise RuntimeError("Unable to list the files to check")
    return [
        item.decode("utf-8", errors="surrogateescape")
        for item in result.stdout.split(b"\0")
        if item
    ]


def staged_paths(root: Path) -> list[str]:
    return _paths(root, "diff", "--cached", "--name-only", "--diff-filter=ACMRTUXB")


def tracked_paths(root: Path) -> list[str]:
    return _paths(root, "ls-files")


def staged_size(root: Path, path: str) -> int:
    result = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-s", f":{path}"],
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Unable to inspect staged file size: {path}")
    try:
        return int(result.stdout.strip())
    except ValueError as exc:
        raise RuntimeError(f"Invalid staged file size for {path}") from exc


def staged_content(root: Path, path: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(root), "show", f":{path}"], capture_output=True, check=False
    )
    if result.returncode:
        raise RuntimeError(f"Unable to inspect staged file: {path}")
    return result.stdout


def inspect(root: Path, paths: list[str]) -> list[str]:
    """Return a message for each problem in the given files, as they are in the Git index."""
    violations: list[str] = []
    for path in paths:
        problem = path_problem(path)
        if problem is not None:
            violations.append(f"{path}: {problem}")
        size = staged_size(root, path)
        if size > MAX_FILE_BYTES:
            violations.append(f"{path}: file exceeds 10 MiB")
            continue
        problem = content_problem(path, staged_content(root, path))
        if problem is not None:
            violations.append(f"{path}: {problem}")
    return violations


def main(*, all_files: bool = False) -> int:
    try:
        root = repository_root()
        violations = inspect(root, tracked_paths(root) if all_files else staged_paths(root))
    except RuntimeError as exc:
        print(f"ora2pbi customer-data check failed: {exc}", file=sys.stderr)
        return 2
    if violations:
        print(
            "ora2pbi customer-data guard rejected these files:"
            if all_files
            else "ora2pbi-pre-commit blocked this commit:",
            file=sys.stderr,
        )
        for violation in violations:
            print(f"  - {violation}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
