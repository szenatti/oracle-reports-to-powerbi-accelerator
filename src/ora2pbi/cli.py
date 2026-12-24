"""Command-line entry point for the migration accelerator."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import typer
import yaml
from pydantic import ValidationError

from ora2pbi import __version__
from ora2pbi.assessment.config import load_assessment_config
from ora2pbi.config import (
    DEFAULT_DECISIONS,
    DatabaseStrategy,
    MigrationConfig,
    ReportTarget,
    detect_language,
    load_migration_config,
)
from ora2pbi.discovery.config import load_discovery_config
from ora2pbi.security import exposed_to_git, verify_repository
from ora2pbi.state import WorkItemStore

app = typer.Typer(
    no_args_is_help=True,
    help="Local-first Oracle Reports to Power BI toolkit.",
    # A traceback must never print local variables, which hold report content.
    pretty_exceptions_show_locals=False,
)
security_app = typer.Typer(no_args_is_help=True, help="Repository and customer-data protection.")
app.add_typer(security_app, name="security")
WORKSPACE_OPTION = typer.Option(None, "--workspace", help="External workspace directory.")
FORMAT_OPTION = typer.Option("human", "--format", help="Output format: human or agent.")

INPUT_DIRECTORIES = ("oracle-reports", "database-schema")
OUTPUT_DIRECTORIES = (
    "inventory",
    "ir",
    "assessment",
    "migration-plan",
    "paginated-reports",
    "powerbi-projects",
    "extraction",
    "migration-reports",
)

_DECISION_VALUES = {
    "database_strategy": frozenset(item.value for item in DatabaseStrategy),
    "target": frozenset(item.value for item in ReportTarget),
}
_AUTO_TARGET = "auto"
_OPAQUE_ID = re.compile(r"^RPT-[0-9]{4,8}$")


def workspace_warnings(workspace: Path) -> list[str]:
    """Return codes for workspace locations that break extraction or expose customer data."""
    warnings: list[str] = []
    text = str(workspace)
    if re.search(r"[(),]", text):
        warnings.append("WORKSPACE_PATH_UNSUPPORTED_BY_RWCONVERTER")
    synced = [os.environ.get(name, "") for name in ("OneDrive", "OneDriveCommercial")]
    if "onedrive" in text.casefold() or any(
        root and text.casefold().startswith(root.casefold()) for root in synced
    ):
        warnings.append("WORKSPACE_IN_SYNCED_FOLDER")
    if exposed_to_git(workspace):
        warnings.append("WORKSPACE_IN_UNPROTECTED_GIT_REPOSITORY")
    return warnings


def _repository_root() -> Path:
    return Path.cwd().resolve()


def _workspace(root: Path, requested: Path | None = None) -> Path:
    configured = requested or (
        Path(os.environ["ORA2PBI_WORKSPACE"]) if os.environ.get("ORA2PBI_WORKSPACE") else None
    )
    return (configured or root).expanduser().resolve()


def _summarise(output_root: Path, result: dict[str, Any], migration: MigrationConfig) -> None:
    """Refresh output/README.md and point the phase summary at it."""
    from ora2pbi.summary import write_output_summary

    result["summary_file"] = write_output_summary(output_root, migration.conversion).name


def _emit(data: dict[str, Any], output_format: str, root: Path) -> None:
    if output_format not in {"human", "agent"}:
        raise typer.BadParameter("--format must be human or agent")
    if output_format == "agent":
        typer.echo(json.dumps(data, sort_keys=True, default=str))
    else:
        for key, value in data.items():
            if isinstance(value, (dict, list)):
                typer.echo(f"{key}: {json.dumps(value, sort_keys=True)}")
            else:
                typer.echo(f"{key}: {value}")


def _phase_configuration(root: Path, command: str, output_format: str) -> MigrationConfig:
    verification = verify_repository(root)
    if not verification.passed:
        data = verification.as_dict()
        data.update(command=command, status="needs_attention")
        _emit(data, output_format, root)
        raise typer.Exit(code=1)
    migration_path = root / "config" / "migration.yaml"
    if not migration_path.is_file():
        migration_path = root / "config" / "migration.example.yaml"
    migration = load_migration_config(migration_path)
    if migration.database.strategy is None or migration.targets.fallback is None:
        _emit(
            {
                "command": command,
                "status": "needs_attention",
                "checks": [{"name": "migration_configuration", "passed": False}],
            },
            output_format,
            root,
        )
        typer.echo(
            "Resolve the database strategy and the report target before this phase; "
            "`ora2pbi configure --defaults` applies the documented defaults.",
            err=True,
        )
        raise typer.Exit(code=2)
    return migration


def _stop(exc: ValueError) -> typer.Exit:
    """Report a phase that cannot run and return the exit to raise."""
    # Validation errors quote the invalid input, which can be customer content.
    message = (
        "A file written by an earlier step is invalid; run the steps again from discover."
        if isinstance(exc, ValidationError)
        else str(exc)
    )
    typer.echo(message, err=True)
    return typer.Exit(code=2)


def _parse_report_ids(reports: str | None) -> list[str] | None:
    if reports is None:
        return None
    selected_ids = [item.strip() for item in reports.split(",") if item.strip()]
    if not selected_ids:
        raise typer.BadParameter("--reports must contain at least one report ID")
    if any(not _OPAQUE_ID.fullmatch(item) for item in selected_ids):
        raise typer.BadParameter("--reports accepts only opaque RPT-nnnn IDs")
    if len(set(selected_ids)) != len(selected_ids):
        raise typer.BadParameter("--reports must not contain duplicate report IDs")
    return selected_ids


def _set_yaml_scalar(text: str, section: str, key: str, value: str) -> str | None:
    """Replace one top-level section's direct scalar child, keeping comments and layout."""
    lines = text.splitlines(keepends=True)
    current: str | None = None
    child_indent: str | None = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line[0].isspace():
            current = stripped.split(":", 1)[0].strip()
            child_indent = None
            continue
        if current != section:
            continue
        indent = line[: len(line) - len(line.lstrip())]
        if child_indent is None:
            child_indent = indent
        if indent != child_indent:
            continue
        match = re.match(rf"^\s+{re.escape(key)}\s*:[^#\r\n]*(\s+#[^\r\n]*)?(\r?\n)?$", line)
        if match:
            comment, newline = match.groups()
            lines[index] = f"{indent}{key}: {value}{comment or ''}{newline or ''}"
            return "".join(lines)
    return None


def _copy_examples(root: Path, target: Path) -> int:
    """Copy the synthetic examples into input folders that hold no other files."""
    copied = 0
    pairs = (
        (root / "examples" / "oracle-reports", target / "input" / "oracle-reports"),
        (root / "examples" / "database-schema", target / "input" / "database-schema"),
    )
    for source_dir, destination_dir in pairs:
        examples = {path.name for path in source_dir.iterdir() if path.is_file()} - {".gitkeep"}
        if destination_dir.is_dir() and any(
            path.name not in examples and path.name != ".gitkeep"
            for path in destination_dir.iterdir()
        ):
            raise ValueError(
                "The input folders already hold other files; copy the examples into a "
                "separate workspace with --workspace instead"
            )
    for source_dir, destination_dir in pairs:
        destination_dir.mkdir(parents=True, exist_ok=True)
        for source in sorted(source_dir.iterdir()):
            destination = destination_dir / source.name
            if source.is_file() and source.name != ".gitkeep" and not destination.exists():
                shutil.copyfile(source, destination)
                copied += 1
    return copied


@app.command()
def init(
    examples: bool = typer.Option(
        False,
        "--examples",
        help="Copy the synthetic example reports and schema into empty input folders.",
    ),
    workspace: Path | None = WORKSPACE_OPTION,
    output_format: str = FORMAT_OPTION,
) -> None:
    """Create empty workspace placeholders and a local config copy without overwriting files."""
    root = _repository_root()
    target = _workspace(root, workspace)
    created = 0
    for base, directories in (("input", INPUT_DIRECTORIES), ("output", OUTPUT_DIRECTORIES)):
        for name in directories:
            folder = target / base / name
            folder.mkdir(parents=True, exist_ok=True)
            placeholder = folder / ".gitkeep"
            if not placeholder.exists():
                placeholder.touch()
                created += 1
    config_path = root / "config" / "migration.yaml"
    example_path = root / "config" / "migration.example.yaml"
    copied_config = False
    if not config_path.exists() and example_path.is_file():
        shutil.copyfile(example_path, config_path)
        copied_config = True
    copied_examples = 0
    if examples:
        try:
            copied_examples = _copy_examples(root, target)
        except (OSError, ValueError) as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from exc
    _emit(
        {
            "command": "init",
            "created_placeholders": created,
            "config_created": copied_config,
            "examples_copied": copied_examples,
            "workspace": str(target),
            "status": "ready",
        },
        output_format,
        root,
    )


@app.command()
def configure(
    database_strategy: str | None = typer.Option(
        None,
        "--database-strategy",
        help="oracle-retained, azure-sql-mi, azure-sql-db, fabric-warehouse, fabric-lakehouse "
        "or offline-assessment.",
    ),
    target: str | None = typer.Option(
        None,
        "--target",
        help="Target for every report: paginated, interactive or both; auto lets the "
        "assessment choose for each report.",
    ),
    language: str | None = typer.Option(
        None, "--language", help="Report language for formats, for example en-AU."
    ),
    page_size: str | None = typer.Option(
        None, "--page-size", help="Page size when a report sets none: letter or a4."
    ),
    defaults: bool = typer.Option(
        False,
        "--defaults",
        help="Set every decision that is still empty to its documented default: "
        "oracle-retained, paginated, this computer's language (else en-US) and letter.",
    ),
    output_format: str = FORMAT_OPTION,
) -> None:
    """Show or set the Step 0 decisions."""
    root = _repository_root()
    config_path = root / "config" / "migration.yaml"
    example_path = root / "config" / "migration.example.yaml"
    if (
        database_strategy is not None
        and database_strategy not in _DECISION_VALUES["database_strategy"]
    ):
        raise typer.BadParameter("--database-strategy is not a supported strategy")
    if target is not None and target not in _DECISION_VALUES["target"] | {_AUTO_TARGET}:
        raise typer.BadParameter("--target must be paginated, interactive, both or auto")
    if language is not None and not re.fullmatch(r"[a-z]{2,3}(-[A-Z]{2})?", language):
        raise typer.BadParameter("--language must be a language tag such as en-AU")
    if page_size is not None and page_size not in {"letter", "a4"}:
        raise typer.BadParameter("--page-size must be letter or a4")
    created = False
    if not config_path.exists():
        if not example_path.is_file():
            typer.echo("config/migration.example.yaml is missing; restore it first.", err=True)
            raise typer.Exit(code=2)
        shutil.copyfile(example_path, config_path)
        created = True
    applied: dict[str, str] = {}
    default_target: str | None = None
    if defaults or target == _AUTO_TARGET:
        try:
            current = load_migration_config(config_path)
        except ValueError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        chosen_by_assessment = (
            current.targets.all_reports is None if target is None else target == _AUTO_TARGET
        )
        if chosen_by_assessment and current.targets.default is None:
            default_target = DEFAULT_DECISIONS["default_target"]
            applied["default_target"] = "default"
    if defaults:
        if database_strategy is None and current.database.strategy is None:
            database_strategy = DEFAULT_DECISIONS["database_strategy"]
            applied["database_strategy"] = "default"
        if language is None and current.conversion.language is None:
            detected = detect_language()
            language = detected or DEFAULT_DECISIONS["language"]
            applied["language"] = "computer" if detected else "default"
        if page_size is None and current.conversion.default_page_size is None:
            page_size = DEFAULT_DECISIONS["default_page_size"]
            applied["default_page_size"] = "default"
    updated = False
    decisions = (
        ("database", "strategy", database_strategy),
        ("targets", "all_reports", "null" if target == _AUTO_TARGET else target),
        ("targets", "default", default_target),
        ("conversion", "language", language),
        ("conversion", "default_page_size", page_size),
    )
    if any(value is not None for _, _, value in decisions):
        text = config_path.read_text(encoding="utf-8")
        for section, key, value in decisions:
            if value is None:
                continue
            if section == "conversion" and not re.search(r"(?m)^conversion:", text):
                # Configuration written before these decisions existed gains the section.
                text = text.rstrip("\n") + (
                    "\nconversion:\n  language: null\n  default_page_size: null\n"
                    "  profiles: []\n"
                )
            if key == "all_reports" and not re.search(r"(?m)^[ \t]+all_reports\s*:", text):
                # Configuration written before this decision existed gains the setting.
                text = re.sub(
                    r"(?m)^(targets:[^\n]*\n(?:[ \t]*#[^\n]*\n|[ \t]*\n)*)([ \t]+)",
                    r"\1\2all_reports: null\n\2",
                    text,
                    count=1,
                )
            changed = _set_yaml_scalar(text, section, key, value)
            if changed is None:
                typer.echo(
                    f"{section}.{key} was not found in config/migration.yaml; set it by hand.",
                    err=True,
                )
                raise typer.Exit(code=2)
            text = changed
        try:
            MigrationConfig.model_validate(yaml.safe_load(text))
        except (yaml.YAMLError, ValueError) as exc:
            typer.echo("The updated configuration is not valid; no change was made.", err=True)
            raise typer.Exit(code=2) from exc
        config_path.write_text(text, encoding="utf-8", newline="\n")
        updated = True
    try:
        migration = load_migration_config(config_path)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    strategy = migration.database.strategy
    targets = migration.targets
    _emit(
        {
            "command": "configure",
            "status": "ready" if strategy and targets.fallback else "needs_attention",
            "database_strategy": strategy.value if strategy else None,
            "target_for_all_reports": targets.all_reports.value if targets.all_reports else None,
            "default_target": targets.default.value if targets.default else None,
            "language": migration.conversion.language,
            "default_page_size": (
                migration.conversion.default_page_size.value
                if migration.conversion.default_page_size
                else None
            ),
            "config_created": created,
            "config_updated": updated,
            "defaults_applied": applied,
        },
        output_format,
        root,
    )


@app.command()
def doctor(output_format: str = FORMAT_OPTION) -> None:
    """Check local runtime prerequisites without accessing customer files."""
    from ora2pbi.validation.pbip_checks import resolve_schema_folder
    from ora2pbi.validation.rdl_checks import resolve_schema_path

    root = _repository_root()
    checks = {
        "python_312": sys.version_info[:2] == (3, 12),
        "configuration": (root / "config" / "migration.yaml").is_file()
        or (root / "config" / "migration.example.yaml").is_file(),
        "workspace": _workspace(root).is_dir(),
    }
    _emit(
        {
            "command": "doctor",
            "version": __version__,
            "checks": checks,
            "warnings": workspace_warnings(_workspace(root)),
            "rdl_schema_available": resolve_schema_path(root) is not None,
            "pbir_schema_available": resolve_schema_folder(root) is not None,
            "status": "ready" if all(checks.values()) else "needs_attention",
        },
        output_format,
        root,
    )


@security_app.command("verify")
def security_verify(
    workspace: Path | None = WORKSPACE_OPTION,
    output_format: str = FORMAT_OPTION,
) -> None:
    """Verify repository protections before adding any customer data."""
    root = _repository_root()
    result = verify_repository(root)
    data = result.as_dict()
    data["command"] = "security_verify"
    data["workspace"] = str(_workspace(root, workspace))
    _emit(data, output_format, root)
    if not result.passed:
        raise typer.Exit(code=1)


@app.command()
def status(
    workspace: Path | None = WORKSPACE_OPTION,
    output_format: str = FORMAT_OPTION,
) -> None:
    """Summarise work-item and migration plan status."""
    root = _repository_root()
    target = _workspace(root, workspace)
    state_path = target / "output" / "migration-reports" / ".migration-state.json"
    items = WorkItemStore(state_path).list_items()
    counts = Counter(item.get("status", "pending") for item in items.values())
    from ora2pbi.naming import inventory_names
    from ora2pbi.planning.readiness import plan_status

    current = plan_status(target / "output", target / "input")
    _emit(
        {
            "command": "status",
            "state_items": len(items),
            "counts": dict(sorted(counts.items())),
            "status": "ready",
            "plan_status": current["status"],
            "plan_valid": current["plan_valid"],
            "reason_codes": current["reason_codes"],
            "report_names": inventory_names(target / "output"),
            "workspace": str(target),
            "message": (
                "Conversion to paginated reports and Power BI projects is available; validating "
                "data and rendering, and deployment, are not."
            ),
        },
        output_format,
        root,
    )


@app.command()
def discover(
    reports: str | None = typer.Option(
        None, "--reports", help="Comma-separated report IDs to rediscover."
    ),
    changed: bool = typer.Option(False, "--changed", help="Process only changed sources."),
    workspace: Path | None = WORKSPACE_OPTION,
    output_format: str = FORMAT_OPTION,
) -> None:
    """Scan local inputs and write a deterministic inventory after safety and target gates."""
    root = _repository_root()
    migration = _phase_configuration(root, "discover", output_format)

    discovery_path = root / "config" / "discovery.yaml"
    if not discovery_path.is_file():
        discovery_path = root / "config" / "discovery.example.yaml"
    settings = load_discovery_config(discovery_path)
    selected_ids = _parse_report_ids(reports)
    target = _workspace(root, workspace)
    from ora2pbi.discovery.engine import discover as run_discovery

    try:
        result = run_discovery(
            target / "input",
            target / "output",
            settings,
            report_ids=selected_ids,
            changed_only=changed,
        )
    except ValueError as exc:
        raise _stop(exc) from exc
    _summarise(target / "output", result, migration)
    _emit(result, output_format, root)


@app.command()
def assess(
    reports: str | None = typer.Option(
        None, "--reports", help="Comma-separated report IDs to assess."
    ),
    workspace: Path | None = WORKSPACE_OPTION,
    output_format: str = FORMAT_OPTION,
) -> None:
    """Score inventoried reports and recommend Power BI targets."""
    root = _repository_root()
    migration = _phase_configuration(root, "assess", output_format)
    assert migration.database.strategy is not None
    assert migration.targets.fallback is not None
    selected_ids = _parse_report_ids(reports)
    assessment_path = root / "config" / "assessment.yaml"
    if not assessment_path.is_file():
        assessment_path = root / "config" / "assessment.example.yaml"
    settings = load_assessment_config(assessment_path)
    from ora2pbi.assessment.engine import run_assessment

    try:
        result = run_assessment(
            _workspace(root, workspace) / "output",
            settings,
            migration.targets.fallback.value,
            migration.database.strategy.value,
            selected_ids,
            migration.targets.overrides,
            migration.targets.all_reports.value if migration.targets.all_reports else None,
        )
    except ValueError as exc:
        raise _stop(exc) from exc
    _summarise(_workspace(root, workspace) / "output", result, migration)
    _emit(result, output_format, root)


@app.command()
def plan(
    workspace: Path | None = WORKSPACE_OPTION,
    output_format: str = FORMAT_OPTION,
) -> None:
    """Generate a deterministic migration plan."""
    root = _repository_root()
    migration = _phase_configuration(root, "plan", output_format)
    assert migration.database.strategy is not None
    assert migration.targets.fallback is not None
    from ora2pbi.planning.engine import run_plan

    try:
        result = run_plan(
            _workspace(root, workspace) / "output",
            migration.database.strategy.value,
            migration.targets.fallback.value,
            migration.targets.all_reports.value if migration.targets.all_reports else None,
        )
    except ValueError as exc:
        raise _stop(exc) from exc
    _summarise(_workspace(root, workspace) / "output", result, migration)
    _emit(result, output_format, root)


@app.command()
def convert(
    reports: str | None = typer.Option(
        None, "--reports", help="Comma-separated report IDs to convert."
    ),
    accept_overwrite: bool = typer.Option(
        False,
        "--accept-overwrite",
        help="Overwrite generated files even if they were edited after generation.",
    ),
    workspace: Path | None = WORKSPACE_OPTION,
    output_format: str = FORMAT_OPTION,
) -> None:
    """Convert planned reports into paginated reports (RDL) and Power BI projects (PBIP)."""
    root = _repository_root()
    migration = _phase_configuration(root, "convert", output_format)
    assert migration.database.strategy is not None
    target = _workspace(root, workspace)
    selected_ids = _parse_report_ids(reports)
    from ora2pbi.conversion.engine import ConversionGateError, run_conversion
    from ora2pbi.validation.pbip_checks import resolve_schema_folder
    from ora2pbi.validation.rdl_checks import resolve_schema_path

    try:
        result = run_conversion(
            target / "output",
            target / "input",
            migration.database.strategy.value,
            selected_ids,
            resolve_schema_path(root),
            accept_overwrite,
            migration.conversion.language,
            (
                migration.conversion.default_page_size.value
                if migration.conversion.default_page_size
                else None
            ),
            {item.report_id: item.profile for item in migration.conversion.profiles},
            resolve_schema_folder(root),
        )
    except ConversionGateError as exc:
        _emit(
            {
                "command": "convert",
                "status": "needs_attention",
                "plan_valid": False,
                "reason_codes": exc.reason_codes,
            },
            output_format,
            root,
        )
        raise typer.Exit(code=3) from exc
    except ValueError as exc:
        raise _stop(exc) from exc
    _summarise(target / "output", result, migration)
    _emit(result, output_format, root)
    if result["counts"].get("reports_failed"):
        raise typer.Exit(code=1)
    if result["status"] == "needs_attention":
        raise typer.Exit(code=2)


if __name__ == "__main__":
    app()
