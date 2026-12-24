"""Rules that keep customer files and secrets out of the repository.

Standard library only: the pre-commit hook and the CI guard run them before any package
is installed.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

# Generated .rdl files embed customer SQL and object names, like their sources.
CUSTOMER_EXTENSIONS = {
    ".xml",
    ".rdf",
    ".rex",
    ".rep",
    ".jsp",
    ".pld",
    ".pll",
    ".pdf",
    ".xls",
    ".xlsx",
    ".doc",
    ".docx",
    ".ppt",
    ".pptx",
    ".csv",
    ".rdl",
    # Power BI project files: the semantic model embeds the customer's SQL.
    ".tmdl",
    ".pbip",
    ".pbir",
    ".pbism",
    # Archives can hold any of the above.
    ".zip",
    ".7z",
    ".gz",
    ".tar",
}
SENSITIVE_EXTENSIONS = {
    ".pem",
    ".p12",
    ".pfx",
    ".key",
    ".ora",
    ".wallet",
    ".sso",
    ".jks",
    ".dmp",
    ".pbix",
    ".pbit",
}
# The only places where other files may be committed, by folder and file name ending. Data
# exports, screenshots and generated reports look like ordinary files, so anything that is
# not listed is refused; add a rule here when the toolkit needs a new kind of file.
_ALLOWED: tuple[tuple[str, tuple[str, ...]], ...] = (
    (".github/", (".md", ".yml", ".yaml")),
    ("config/", (".example.yaml",)),
    ("docs/", (".md",)),
    (
        "examples/",
        (
            ".md",
            ".xml",
            ".csv",
            ".sql",
            ".rdl",
            ".pbip",
            ".pbir",
            ".pbism",
            ".tmdl",
            ".json",
            "/.platform",
            "/.gitignore",
        ),
    ),
    ("schemas/", (".schema.json",)),
    ("scripts/", (".py", ".sh", ".ps1", ".sql")),
    ("src/", (".py", "/py.typed")),
    ("tests/", (".py", ".json")),
)
_ALLOWED_AT_ROOT = frozenset(
    {
        ".editorconfig",
        ".gitattributes",
        ".gitignore",
        ".mcp.json",
        "AGENTS.md",
        "CHANGELOG.md",
        "CODE_OF_CONDUCT.md",
        "CONTRIBUTING.md",
        "LICENSE",
        "README.md",
        "SECURITY.md",
        "SUPPORT.md",
        "THIRD_PARTY_NOTICES.md",
        "pyproject.toml",
        "uv.lock",
    }
)
_PLACEHOLDER = r"(?:[\"']?(?:\$\{|\{\{|<|%|&|YOUR_|REPLACE_ME|PLACEHOLDER|EXAMPLE|SET_))"
_SECRET_NAME = r"(?:password|passwd|secret|token|api[_-]?key)"
SECRET_ASSIGNMENT = re.compile(
    rf"(?i){_SECRET_NAME}\s*[:=]\s*(?!{_PLACEHOLDER})[A-Za-z0-9/+=_-]{{12,}}"
    rf"|{_SECRET_NAME}[\"']?\s*[:=]\s*(?P<quote>[\"'])(?!{_PLACEHOLDER})"
    r"[^\"'\s]{8,}(?P=quote)"
)
# Gaps are bounded, so a crafted file cannot make the search slow.
_CREDENTIALS = (
    # Connection strings, whatever the password's length or characters.
    re.compile(
        r"(?i)\b(?:data source|server|user id|uid)\s*=[^;\r\n]{1,200};[^\r\n]{0,300}?"
        rf"\b(?:password|pwd)\s*=\s*(?!{_PLACEHOLDER})[^;\s\"']{{3,}}"
    ),
    re.compile(rf"(?i)\baccountkey\s*=\s*(?!{_PLACEHOLDER})[A-Za-z0-9+/=]{{20,}}"),
    # Oracle: account passwords in DDL, and user/password on a CONNECT or sqlplus line.
    re.compile(
        r"(?i)\b(?:(?:create|alter)\s+user\s+\S{1,130}\s+|grant\s[^;]{1,300}?\s)"
        rf"identified\s+by\s+(?!{_PLACEHOLDER})[^\s;]{{4,}}"
    ),
    re.compile(
        r"(?im)^[ \t]*(?:conn|connect|sqlplus)(?:[ \t]+-\S+)*[ \t]+[\"']?[\w$#]+/"
        rf"(?!{_PLACEHOLDER})[^\s/@]{{3,}}(?:@\S+)?(?:[ \t]+as[ \t]+\w+)?[ \t;]*$"
    ),
    # Access tokens with a recognisable form.
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b|\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,500}\.eyJ[A-Za-z0-9_-]{10,2000}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"-----BEGIN (?:[A-Z0-9]{1,20} ){0,4}PRIVATE KEY(?: BLOCK)?-----"),
)
_REPORT_ROOT = re.compile(r"<(?:\w+:)?report\b[^>]*")


def customer_path_problem(path: str) -> str | None:
    """Return why a repository path must not be tracked, for paths that hold customer files."""
    location = PurePosixPath(path.casefold())
    if location.suffix in SENSITIVE_EXTENSIONS:
        return "sensitive customer or credential file must not be committed"
    if location.suffix in CUSTOMER_EXTENSIONS and not path.startswith("examples/"):
        return "customer-type file is outside examples/"
    return None


def path_problem(path: str) -> str | None:
    """Return why a file must not be committed at this path, or None when it may be."""
    name = PurePosixPath(path).name
    folded = path.casefold()
    if folded.startswith(("input/", "output/")):
        return None if name == ".gitkeep" else "customer workspace files must not be committed"
    if name.casefold() == ".mcp.local.json":
        return "local MCP configuration must not be committed"
    if name.casefold() == ".env" or name.casefold().startswith(".env."):
        return "local environment files must not be committed"
    if (
        folded.startswith("config/")
        and folded.endswith((".yaml", ".yml"))
        and not folded.endswith(".example.yaml")
    ):
        return "local decision configuration must not be committed"
    problem = customer_path_problem(path)
    if problem is not None:
        return problem
    if path in _ALLOWED_AT_ROOT:
        return None
    if any(path.startswith(folder) and path.endswith(names) for folder, names in _ALLOWED):
        return None
    return "this kind of file is not expected here; see ora2pbi/protection.py"


def content_problem(path: str, content: bytes) -> str | None:
    """Return why a file's content must not be committed, or None when it may be."""
    if PurePosixPath(path).name == ".gitkeep":
        return "customer workspace files must not be committed" if content else None
    # Windows PowerShell 5.1 writes redirected output as UTF-16.
    encoding = "utf-16" if content[:2] in {b"\xff\xfe", b"\xfe\xff"} else "utf-8"
    text = content.decode(encoding, errors="ignore")
    if any(pattern.search(text) for pattern in (SECRET_ASSIGNMENT, *_CREDENTIALS)):
        return "possible secret pattern detected"
    if path.startswith("examples/") and path.casefold().endswith(".xml"):
        root = _REPORT_ROOT.search(text)
        if root is None or not re.search(r"\bname\s*=\s*[\"']SYNTHETIC", root.group()):
            return "example reports must be synthetic, with a name that starts with SYNTHETIC"
    return None
