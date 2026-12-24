"""Convert planned reports into Power BI paginated reports (RDL) and Power BI projects (PBIP).

Conversion runs only against a current migration plan and reads only the CRD. The
plan's target decides the output: a paginated report, an interactive Power BI
project, or both. Each output gets a trace that maps every CRD component to its
place, static L0/L1 check results, a consolidated-report section and a register
update. A generated file or project that someone has edited is never overwritten
unless that is explicitly accepted; a `.proposed` sibling is written instead.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ora2pbi import __version__
from ora2pbi.assessment.engine import _markdown_literal, _markdown_text
from ora2pbi.conversion.models import (
    ConversionFindingRecord,
    ConversionTrace,
    GenerationManifest,
    ManifestEntry,
    ProjectTrace,
    StaticCheckRecord,
    TraceComponent,
)
from ora2pbi.crd.models import CommonReportDefinition
from ora2pbi.generators.pbip import PbipResult, generate_pbip
from ora2pbi.generators.rdl import GenerationOptions, RdlResult, generate_rdl
from ora2pbi.naming import inventory_names, migration_report_path, with_names
from ora2pbi.planning.models import MigrationPlan, PlanReport
from ora2pbi.planning.readiness import load_plan, plan_status
from ora2pbi.register import (
    ConversionStatus,
    MigrationRegister,
    export_csv,
    export_json,
    export_markdown,
)
from ora2pbi.state import InvalidTransition, WorkItemStore, WorkStatus
from ora2pbi.validation.pbip_checks import JsonSchemaStore, PbipCheckResult, check_pbip
from ora2pbi.validation.rdl_checks import RdlCheckResult, check_rdl, load_schema

SUPPORTED_STRATEGIES = frozenset({"oracle-retained", "offline-assessment"})
PAGINATED_DIRECTORY = "paginated-reports"
PROJECTS_DIRECTORY = "powerbi-projects"
PAGINATED_TARGETS = frozenset({"paginated", "both"})
INTERACTIVE_TARGETS = frozenset({"interactive", "both"})
MANIFEST_NAME = ".generation-manifest.json"
_MARKER = "<!-- PHASE:CONVERSION -->"
_SEVERITY_LABELS = {"error": "CRITICAL", "warning": "WARNING", "info": "INFO"}
_LEVEL_LABELS = {
    "pass": "passed",
    "pass_with_warnings": "passed with warnings",
    "fail": "failed",
    "not_run": "not run",
}
_CATEGORIES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("GENERATED_FILE",), "Generated files"),
    (("UNMODELLED", "UNKNOWN_"), "Unrecognised source construct"),
    (("DATA_SOURCE", "QUERY", "LEXICAL", "DATA_LINK", "FIELD_NOT", "FIELD_FROM"), "Data"),
    (("PARAMETER", "VALIDATION_TRIGGER"), "Parameters"),
    (("FORMULA", "SUMMARY", "PLACEHOLDER", "SYSDATE", "TRIGGER"), "Business logic"),
)
_MITIGATIONS = {
    "Generated files": (
        "Compare the proposed file with the edited file and keep the changes you need; "
        "rerun with --accept-overwrite only when the edits can be discarded."
    ),
    "Unrecognised source construct": (
        "Have the report owner identify this construct and agree how to treat it."
    ),
    "Data": (
        "Review the dataset in Power BI Report Builder and confirm it returns the expected "
        "rows against a test database."
    ),
    "Parameters": (
        "Review the parameter's prompt, default and available values in Power BI Report Builder."
    ),
    "Business logic": (
        "Recreate or confirm the logic in Power BI Report Builder, then compare the results "
        "with the Oracle report output."
    ),
    "Report layout": (
        "Review the layout in Power BI Report Builder and adjust it to the agreed design."
    ),
}
_AFFECTS = {
    "CRITICAL": "The report cannot be published until this is fixed.",
    "WARNING": "The report needs manual work or review before it is used.",
    "INFO": "No action is needed unless this behaviour matters for the report.",
}


class ConversionGateError(ValueError):
    """Raised when conversion is attempted without a current migration plan."""

    def __init__(self, reason_codes: list[str]) -> None:
        super().__init__("Conversion requires a current migration plan")
        self.reason_codes = reason_codes


@dataclass
class _Outcome:
    report_id: str
    status: str
    reason_codes: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    static_checks: dict[str, str] = field(default_factory=dict)
    feature_codes: set[str] = field(default_factory=set)
    check_errors: int = 0
    check_warnings: int = 0
    protected: bool = False
    project_status: str | None = None
    project_counts: dict[str, int] = field(default_factory=dict)
    project_checks: dict[str, str] = field(default_factory=dict)

    def agent_view(self) -> dict[str, Any]:
        view: dict[str, Any] = {
            "report_id": self.report_id,
            "status": self.status,
            "reason_codes": sorted(set(self.reason_codes)),
        }
        if self.counts:
            view["counts"] = self.counts
        if self.static_checks:
            view["static_checks"] = self.static_checks
        if self.project_status:
            view["interactive"] = {
                "status": self.project_status,
                "counts": self.project_counts,
                "static_checks": self.project_checks,
            }
        return view


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_model(path: Path, model: type[Any], message: str) -> Any:
    try:
        return model.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(message) from exc


def _ordered_selection(plan: MigrationPlan, requested: list[str] | None) -> list[str]:
    allowed = {report.report_id for report in plan.reports}
    if requested is not None:
        outside = set(requested) - allowed
        if outside:
            raise ValueError("--reports names reports that are not in the migration plan")
        allowed = set(requested)
    ordered = [report_id for report_id in plan.execution_order if report_id in allowed]
    return ordered + sorted(allowed - set(ordered))


def _replace_file(path: Path, data: bytes) -> None:
    """Write a file beside its target and swap it in, so a failure leaves the old one whole."""
    staging = path.with_name(f".{path.name}.new")
    try:
        staging.write_bytes(data)
        os.replace(staging, path)
    finally:
        staging.unlink(missing_ok=True)


def _replace_folder(folder: Path, files: dict[str, bytes]) -> None:
    """Write a folder beside its target and swap it in, so a failure leaves the old one whole."""
    staging = folder.with_name(f".{folder.name}.new")
    retired = folder.with_name(f".{folder.name}.old")
    for leftover in (staging, retired):
        if leftover.exists():
            shutil.rmtree(leftover)
    try:
        for relative, data in files.items():
            path = staging.joinpath(*relative.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        if folder.exists():
            folder.rename(retired)
        try:
            staging.rename(folder)
        except OSError:
            if retired.exists():
                retired.rename(folder)
            raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    shutil.rmtree(retired, ignore_errors=True)


def _write_protected(
    path: Path,
    data: bytes,
    report_id: str,
    manifest: GenerationManifest,
    accept_overwrite: bool,
) -> tuple[Path, bool]:
    """Write a generated file unless its previous version was edited after generation."""
    proposed = path.with_name(f"{path.stem}.proposed{path.suffix}")
    digest = _sha256(data)
    if path.exists() and not accept_overwrite:
        current = _sha256(path.read_bytes())
        recorded = manifest.files.get(path.name)
        if current != digest and (recorded is None or recorded.sha256 != current):
            _replace_file(proposed, data)
            return proposed, True
    _replace_file(path, data)
    manifest.files[path.name] = ManifestEntry(report_id=report_id, sha256=digest)
    if proposed.exists():
        proposed.unlink()
    return path, False


def _write_project(
    root: Path,
    stem: str,
    files: dict[str, bytes],
    report_id: str,
    manifest: GenerationManifest,
    accept_overwrite: bool,
) -> tuple[Path, bool]:
    """Write a generated project folder unless it was edited after generation.

    Power BI Desktop keeps local settings and a cache under ``.pbi`` folders; they
    are not edits. Any other changed, added or removed file is, so the new project
    is written to ``<name>.proposed`` instead.
    """
    folder = root / stem
    proposed = root / f"{stem}.proposed"
    generated = {path: _sha256(data) for path, data in files.items()}
    prefix = f"{stem}/"
    recorded = {
        key[len(prefix) :]: entry.sha256
        for key, entry in manifest.files.items()
        if key.startswith(prefix)
    }
    edited = unchanged = False
    if folder.exists():
        current = {
            path.relative_to(folder).as_posix(): _sha256(path.read_bytes())
            for path in folder.rglob("*")
            if path.is_file() and ".pbi" not in path.relative_to(folder).parts
        }
        unchanged = current == generated
        edited = not accept_overwrite and not unchanged and current != recorded
    target = proposed if edited else folder
    if not unchanged:
        _replace_folder(target, files)
    if not edited:
        for key in [key for key in manifest.files if key.startswith(prefix)]:
            del manifest.files[key]
        for relative, digest in generated.items():
            manifest.files[prefix + relative] = ManifestEntry(report_id=report_id, sha256=digest)
        if proposed.exists():
            shutil.rmtree(proposed)
    return target, edited


def _project_digest(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.encode("utf-8") + b"\0" + files[path] + b"\0")
    return digest.hexdigest()


def _category(code: str) -> str:
    for prefixes, category in _CATEGORIES:
        if any(code.startswith(prefix) or prefix in code for prefix in prefixes):
            return category
    return "Report layout"


def _location(trace_id: str | None) -> str:
    if trace_id is None:
        return "Report"
    return f"`{_markdown_literal(_markdown_text(trace_id))}`"


def _conversion_section(
    outcome: _Outcome,
    trace: ConversionTrace | None,
    plan_report: PlanReport | None,
    note: str | None = None,
    file_stem: str | None = None,
    project: ProjectTrace | None = None,
) -> str:
    lines = [_MARKER, "## 3. Conversion", ""]
    if trace is None and project is None:
        lines.extend([note or "Not converted.", "", ""])
        return "\n".join(lines)
    if trace is not None:
        lines.extend(_paginated_lines(outcome, trace, file_stem))
    if project is not None:
        lines.extend(_project_lines(outcome, project, file_stem, 7 if trace is not None else 1))
    if note:
        lines.extend([note, "", ""])
    return "\n".join(lines)


def _paginated_lines(
    outcome: _Outcome, trace: ConversionTrace, file_stem: str | None
) -> list[str]:
    lines: list[str] = []
    counts = trace.status_counts
    levels = trace.static_checks
    manual = counts.get("manual", 0) + counts.get("unsupported", 0)
    if "fail" in levels.values():
        status = "Generated, but the static checks failed; fix the problems in 3.3 first"
    elif manual:
        status = f"Converted; {manual} components need manual work"
    else:
        status = "Converted"
    if outcome.protected:
        status += "; a proposed file was written because the previous file was edited"
    lines.extend(
        [
            "### 3.1 Summary",
            "",
            "> ### Conversion Summary",
            f"> - **Status:** {status}",
            "> - **Target:** Power BI paginated report (RDL 2016/01)",
            f"> - **Generated file:** `{trace.rdl_file}`",
            f"> - **Trace:** `{PAGINATED_DIRECTORY}/{file_stem or trace.report_id}.trace.json`",
            f"> - **Database strategy:** {trace.database_strategy}; the Oracle SQL is kept "
            "verbatim",
            f"> - **Components:** {counts.get('auto', 0)} Auto, {counts.get('manual', 0)} "
            f"Manual, {counts.get('unsupported', 0)} Unsupported",
            f"> - **Static checks:** L0 {_LEVEL_LABELS[levels['L0']]}; RDL schema "
            f"{_LEVEL_LABELS[levels['L0_XSD']]}"
            + (
                " (run `scripts/setup/fetch_rdl_schema.py` to enable it)"
                if levels["L0_XSD"] == "not_run"
                else ""
            )
            + f"; L1 {_LEVEL_LABELS[levels['L1']]}",
            "> - **Validation:** Not run. Static checks do not show that the report returns "
            "the same data or layout as the Oracle report.",
            "",
            "### 3.2 Findings",
            "",
        ]
    )
    actionable: list[tuple[str, str, str]] = []
    for finding in trace.findings:
        severity = _SEVERITY_LABELS[finding.severity]
        category = _category(finding.code)
        code = _markdown_literal(_markdown_text(finding.code))
        mitigation = _MITIGATIONS.get(category, _MITIGATIONS["Report layout"])
        lines.extend(
            [
                f"#### Finding {finding.id}: {code}",
                "",
                "| Field | Value |",
                "| --- | --- |",
                f"| **Severity** | {severity} |",
                f"| **Category** | {category} |",
                f"| **Location** | {_location(finding.trace_id)} |",
                f"| **Affects** | {_AFFECTS[severity]} |",
                "",
                f"**Explanation:** {_markdown_text(finding.message)}.",
                "",
                f"**Mitigation:** {mitigation}",
                "",
            ]
        )
        if severity != "INFO":
            priority = "Must Fix" if severity == "CRITICAL" else "Should Review"
            actionable.append((priority, finding.id, mitigation))
    if not trace.findings:
        lines.extend(["No conversion findings were recorded.", ""])
    lines.extend(
        [
            "### 3.3 Static checks",
            "",
            "| Level | Severity | Code | Result |",
            "| --- | --- | --- | --- |",
        ]
    )
    lines.extend(
        [
            f"| {check.level} | {_SEVERITY_LABELS[check.severity]} | "
            f"`{_markdown_literal(_markdown_text(check.code))}` | "
            f"{_markdown_text(check.message)} |"
            for check in trace.checks
        ]
        or ["| L0, L1 | - | - | No check reported a problem. |"]
    )
    lines.extend(
        [
            "",
            "### 3.4 Component mapping",
            "",
            "| Component | Kind | Status | Placement | RDL elements |",
            "| --- | --- | --- | --- | --- |",
        ]
    )
    for component in trace.components:
        elements = ", ".join(
            f"`{_markdown_literal(_markdown_text(item))}`" for item in component.rdl_elements
        )
        lines.append(
            f"| {_location(component.trace_id)} | {component.kind} | {component.status} | "
            f"{component.placement} | {elements or '-'} |"
        )
    lines.extend(
        [
            "",
            "### 3.5 Conversion action items",
            "",
            "| # | Priority | Finding | Action | Status |",
            "| ---: | --- | --- | --- | --- |",
        ]
    )
    lines.extend(
        [
            f"| {index} | {priority} | {finding_id} | {_markdown_text(action)} | Open |"
            for index, (priority, finding_id, action) in enumerate(actionable, start=1)
        ]
        or ["| - | - | - | No conversion actions identified. | - |"]
    )
    lines.extend(
        [
            "",
            "### 3.6 Next steps",
            "",
            f"1. Open `{trace.rdl_file}` in Power BI Report Builder.",
            "2. In the `OracleSource` data source, replace `SET_ORACLE_NET_SERVICE_NAME` with "
            "the Oracle net service name, and test the connection.",
            "3. Work through the action items above and replace every `[Manual: …]` placeholder.",
            "4. Run the report against a test database and compare it with the Oracle output.",
            "5. Publish it to a Power BI workspace and bind the data source to an on-premises "
            "data gateway that has a 64-bit Oracle client.",
            "",
            "",
        ]
    )
    return lines


def _project_lines(
    outcome: _Outcome, project: ProjectTrace, file_stem: str | None, number: int
) -> list[str]:
    counts = project.status_counts
    levels = project.static_checks
    manual = counts.get("manual", 0) + counts.get("unsupported", 0)
    if "fail" in levels.values():
        status = "Generated, but the static checks failed; fix the problems below first"
    elif manual:
        status = f"Converted; {manual} components need manual work"
    else:
        status = "Converted"
    if outcome.project_status == "protected":
        status += "; a proposed project was written because the previous one was edited"
    schema_note = (
        " (run `scripts/setup/fetch_pbir_schemas.py` to enable it)"
        if levels.get("L0_SCHEMA") == "not_run"
        else ""
    )
    lines = [
        f"### 3.{number} Interactive report (Power BI project)",
        "",
        "> ### Interactive Conversion Summary",
        f"> - **Status:** {status}",
        "> - **Target:** Power BI project (PBIP) with a TMDL semantic model and a PBIR report",
        f"> - **Generated project:** `{project.project_file}`",
        f"> - **Trace:** `{PROJECTS_DIRECTORY}/{file_stem or project.report_id}.trace.json`",
        f"> - **Database strategy:** {project.database_strategy}; the Oracle SQL is kept "
        "verbatim and runs when the model refreshes",
        f"> - **Components:** {counts.get('auto', 0)} Auto, {counts.get('manual', 0)} "
        f"Manual, {counts.get('unsupported', 0)} Unsupported",
        f"> - **Static checks:** L0 {_LEVEL_LABELS[levels['L0']]}; project schemas "
        f"{_LEVEL_LABELS[levels['L0_SCHEMA']]}{schema_note}; L1 {_LEVEL_LABELS[levels['L1']]}",
        "> - **Validation:** Not run. The project has not been opened in Power BI Desktop or "
        "refreshed against Oracle.",
        "",
        "| Finding | Severity | Code | Location | Explanation |",
        "| --- | --- | --- | --- | --- |",
    ]
    lines.extend(
        f"| {finding.id} | {_SEVERITY_LABELS[finding.severity]} | "
        f"`{_markdown_literal(_markdown_text(finding.code))}` | {_location(finding.trace_id)} | "
        f"{_markdown_text(finding.message)}. |"
        for finding in project.findings
    )
    if not project.findings:
        lines.append("| - | - | - | - | No findings were recorded. |")
    lines.extend(["", "| Level | Severity | Code | Result |", "| --- | --- | --- | --- |"])
    lines.extend(
        [
            f"| {check.level} | {_SEVERITY_LABELS[check.severity]} | "
            f"`{_markdown_literal(_markdown_text(check.code))}` | "
            f"{_markdown_text(check.message)} |"
            for check in project.checks
        ]
        or ["| L0, L1 | - | - | No check reported a problem. |"]
    )
    lines.extend(
        [
            "",
            "Next steps for the interactive report:",
            "",
            f"1. Open `{project.project_file}` in Power BI Desktop.",
            "2. In **Transform data > Edit parameters**, set `OracleServer` to the Oracle net "
            "service name and the report parameters to the values to load, then refresh.",
            "3. Work through the warnings above; recreate any formula or summary that was not "
            "converted as a measure.",
            "4. Compare the tables and totals with the Oracle report for the same parameters.",
            "5. Publish it, bind the semantic model to an on-premises data gateway that has a "
            "64-bit Oracle client, and schedule the refresh.",
            "",
            "",
        ]
    )
    return lines


def _update_report_section(
    reports_root: Path, report_id: str, section: str, names: dict[str, str] | None = None
) -> bool:
    names = names or {}
    path = migration_report_path(reports_root, report_id, names)
    if not path.is_file():
        return False
    existing = path.read_text(encoding="utf-8")
    start = existing.find(_MARKER)
    if start < 0:
        return False
    end = existing.find("<!-- PHASE:", start + len(_MARKER))
    if end < 0:
        end = len(existing)
    path.write_text(
        with_names(existing[:start] + section + existing[end:], names),
        encoding="utf-8",
        newline="\n",
    )
    return True


def _mark_conversion(store: WorkItemStore, report_id: str, error_code: str | None) -> None:
    item = store.list_items().get(f"{report_id}:convert")
    status = item.get("status") if item else None
    if status in (WorkStatus.DONE, WorkStatus.FAILED):
        store.reset(report_id, "convert")
        status = WorkStatus.PENDING
    if status in (None, WorkStatus.PENDING):
        store.claim(report_id, "convert")
    elif status != WorkStatus.IN_PROGRESS:
        raise InvalidTransition("Conversion work item has an unsupported status")
    if error_code is None:
        store.complete(report_id, "convert")
    else:
        store.fail(report_id, "convert", error_code)


def _trace_document(
    crd: CommonReportDefinition,
    crd_bytes: bytes,
    result: RdlResult,
    checks: RdlCheckResult,
    rdl_file: str,
    database_strategy: str,
) -> ConversionTrace:
    return ConversionTrace(
        tool_version=__version__,
        report_id=crd.report.id,
        database_strategy=database_strategy,
        crd_sha256=_sha256(crd_bytes),
        rdl_file=rdl_file,
        rdl_sha256=_sha256(result.rdl),
        static_checks=dict(checks.levels),
        status_counts=result.status_counts(),
        components=[
            TraceComponent(
                trace_id=entry.trace_id,
                kind=entry.kind,
                status=entry.status,
                placement=entry.placement,
                rdl_elements=entry.rdl_elements,
                finding_codes=entry.finding_codes,
            )
            for entry in result.trace
        ],
        findings=[
            ConversionFindingRecord(
                id=f"C-{index:03d}",
                code=finding.code,
                severity=finding.severity,
                trace_id=finding.trace_id,
                message=finding.message,
            )
            for index, finding in enumerate(result.findings, start=1)
        ],
        checks=[
            StaticCheckRecord(
                level=check.level, code=check.code, severity=check.severity, message=check.message
            )
            for check in checks.checks
        ],
    )


def _project_trace(
    crd: CommonReportDefinition,
    crd_bytes: bytes,
    result: PbipResult,
    checks: PbipCheckResult,
    project_file: str,
    database_strategy: str,
    stem: str,
) -> ProjectTrace:
    return ProjectTrace(
        tool_version=__version__,
        report_id=crd.report.id,
        report_name=stem,
        database_strategy=database_strategy,
        crd_sha256=_sha256(crd_bytes),
        project_file=project_file,
        project_sha256=_project_digest(result.files),
        static_checks=dict(checks.levels),
        status_counts=result.status_counts(),
        components=[
            TraceComponent(
                trace_id=entry.trace_id,
                kind=entry.kind,
                status=entry.status,
                placement=entry.placement,
                rdl_elements=entry.rdl_elements,
                finding_codes=entry.finding_codes,
            )
            for entry in result.trace
        ],
        findings=[
            ConversionFindingRecord(
                id=f"P-{index:03d}",
                code=finding.code,
                severity=finding.severity,
                trace_id=finding.trace_id,
                message=finding.message,
            )
            for index, finding in enumerate(result.findings, start=1)
        ],
        checks=[
            StaticCheckRecord(
                level=check.level, code=check.code, severity=check.severity, message=check.message
            )
            for check in checks.checks
        ],
    )


@dataclass
class _Context:
    """Run-wide settings shared by every report's conversion."""

    output_root: Path
    database_strategy: str
    schema: Any
    schemas: JsonSchemaStore | None
    manifest: GenerationManifest
    project_manifest: GenerationManifest
    accept_overwrite: bool


@dataclass
class _Converted:
    outcome: _Outcome
    trace: ConversionTrace | None = None
    project: ProjectTrace | None = None
    note: str | None = None


def _convert_report(
    report_id: str,
    plan_report: PlanReport | None,
    covered_hashes: set[str],
    context: _Context,
    file_stem: str | None = None,
    options: GenerationOptions | None = None,
) -> _Converted:
    """Convert one report to its planned targets and return the outcome and traces."""
    if plan_report is None:
        return _Converted(
            _Outcome(report_id, "skipped", ["REPORT_NOT_IN_PLAN"]),
            note="Not converted: the report is not in the migration plan.",
        )
    if plan_report.excluded:
        return _Converted(
            _Outcome(report_id, "skipped", ["REPORT_EXCLUDED"]),
            note="Not converted: the migration plan excludes this report.",
        )
    if plan_report.assessment_status == "not_assessable":
        return _Converted(
            _Outcome(report_id, "skipped", ["REPORT_NOT_ASSESSABLE"]),
            note=(
                "Not converted: the report could not be assessed, for example because only an "
                "RDF binary is available."
            ),
        )
    if plan_report.target not in PAGINATED_TARGETS | INTERACTIVE_TARGETS:
        return _Converted(
            _Outcome(report_id, "skipped", ["TARGET_UNKNOWN"]),
            note="Not converted: the planned target is not paginated, interactive or both.",
        )
    crd_path = context.output_root / "ir" / f"{report_id}.crd.json"
    try:
        crd_bytes = crd_path.read_bytes()
        crd = CommonReportDefinition.model_validate_json(crd_bytes)
    except FileNotFoundError:
        return _Converted(
            _Outcome(report_id, "failed", ["CRD_MISSING"]),
            note="Conversion failed: the Common Report Definition is missing; rerun discover.",
        )
    except (OSError, ValidationError, ValueError):
        return _Converted(
            _Outcome(report_id, "failed", ["CRD_INVALID"]),
            note="Conversion failed: the Common Report Definition is not valid; rerun discover.",
        )
    if crd.report.id != report_id or crd.report.source.sha256 not in covered_hashes:
        return _Converted(
            _Outcome(report_id, "failed", ["CRD_STALE"]),
            note=(
                "Conversion failed: the Common Report Definition does not match the planned "
                "source; rerun discover, assess and plan."
            ),
        )
    stem = file_stem or report_id
    outcome = _Outcome(report_id, "done")
    converted = _Converted(outcome)
    if plan_report.target in PAGINATED_TARGETS:
        try:
            result = generate_rdl(crd, options)
            checks = check_rdl(result.rdl, crd, result.trace, context.schema)
        except Exception:
            # One report must not stop the run. The exception text can quote customer
            # object names, so only a code is kept.
            return _Converted(
                _Outcome(report_id, "failed", ["GENERATION_FAILED"]),
                note=(
                    "Conversion failed: the generator could not process this report's Common "
                    "Report Definition. No report was written."
                ),
            )
        paginated_root = context.output_root / PAGINATED_DIRECTORY
        paginated_root.mkdir(parents=True, exist_ok=True)
        written, protected = _write_protected(
            paginated_root / f"{stem}.rdl",
            result.rdl,
            report_id,
            context.manifest,
            context.accept_overwrite,
        )
        rdl_file = f"{PAGINATED_DIRECTORY}/{written.name}"
        trace = _trace_document(
            crd, crd_bytes, result, checks, rdl_file, context.database_strategy
        )
        trace.report_name = stem
        (paginated_root / f"{stem}.trace.json").write_text(
            json.dumps(trace.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        converted.trace = trace
        if not checks.passed:
            outcome.status = "failed"
            outcome.reason_codes.append("STATIC_CHECKS_FAILED")
        if protected:
            outcome.reason_codes.append("GENERATED_FILE_EDITED")
        outcome.counts = {str(key): value for key, value in result.status_counts().items()}
        outcome.static_checks = dict(checks.levels)
        outcome.feature_codes |= {finding.code for finding in result.findings}
        outcome.feature_codes |= {check.code for check in checks.checks}
        outcome.check_errors += sum(check.severity == "error" for check in checks.checks)
        outcome.check_warnings += sum(check.severity == "warning" for check in checks.checks)
        outcome.protected = protected
    if plan_report.target in INTERACTIVE_TARGETS:
        _convert_project(crd, crd_bytes, stem, context, options, converted)
    return converted


def _convert_project(
    crd: CommonReportDefinition,
    crd_bytes: bytes,
    stem: str,
    context: _Context,
    options: GenerationOptions | None,
    converted: _Converted,
) -> None:
    outcome = converted.outcome
    try:
        project = generate_pbip(crd, stem, options)
        checks = check_pbip(project.files, stem, crd, project.trace, context.schemas)
    except Exception:
        # As for paginated reports, only a code is kept.
        outcome.status = "failed"
        outcome.project_status = "failed"
        outcome.reason_codes.append("PROJECT_GENERATION_FAILED")
        converted.note = (
            "The interactive report could not be generated from this report's Common Report "
            "Definition. No project was written."
        )
        return
    projects_root = context.output_root / PROJECTS_DIRECTORY
    projects_root.mkdir(parents=True, exist_ok=True)
    folder, protected = _write_project(
        projects_root,
        stem,
        project.files,
        crd.report.id,
        context.project_manifest,
        context.accept_overwrite,
    )
    project_file = f"{PROJECTS_DIRECTORY}/{folder.name}/{project.project_file}"
    trace = _project_trace(
        crd, crd_bytes, project, checks, project_file, context.database_strategy, stem
    )
    (projects_root / f"{stem}.trace.json").write_text(
        json.dumps(trace.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    converted.project = trace
    outcome.project_status = "done"
    if not checks.passed:
        outcome.status = "failed"
        outcome.project_status = "failed"
        outcome.reason_codes.append("PROJECT_STATIC_CHECKS_FAILED")
    if protected:
        if outcome.project_status == "done":
            outcome.project_status = "protected"
        outcome.protected = True
        outcome.reason_codes.append("GENERATED_FILE_EDITED")
    outcome.project_counts = {str(key): value for key, value in project.status_counts().items()}
    outcome.project_checks = dict(checks.levels)
    outcome.feature_codes |= {finding.code for finding in project.findings}
    outcome.feature_codes |= {check.code for check in checks.checks}
    outcome.check_errors += sum(check.severity == "error" for check in checks.checks)
    outcome.check_warnings += sum(check.severity == "warning" for check in checks.checks)


def _update_register(
    register_path: Path,
    outcomes: list[_Outcome],
    traces: dict[str, ConversionTrace],
    projects: dict[str, ProjectTrace],
) -> None:
    if not register_path.is_file():
        return
    try:
        register = MigrationRegister.model_validate_json(register_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError("Existing migration register is invalid") from exc
    entries = {entry.report_id: entry for entry in register.reports}
    for outcome in outcomes:
        entry = entries.get(outcome.report_id)
        if entry is None or outcome.status == "skipped":
            continue
        trace = traces.get(outcome.report_id)
        project = projects.get(outcome.report_id)
        entry.conversion_status = (
            ConversionStatus.DONE if outcome.status == "done" else ConversionStatus.FAILED
        )
        entry.error_details = None if outcome.status == "done" else outcome.reason_codes[0]
        locations = [
            item
            for item in (
                trace.rdl_file if trace is not None else None,
                project.project_file if project is not None else None,
            )
            if item
        ]
        entry.generated_report_location = "; ".join(locations) or None
        if trace is not None:
            entry.validation_levels = {**entry.validation_levels, **trace.static_checks}
        if project is not None:
            entry.validation_levels = {
                **entry.validation_levels,
                **{f"PBIP_{key}": value for key, value in project.static_checks.items()},
            }
        entry.last_execution_date = date.today()
        entry.tool_version = __version__
    register_path.write_text(export_json(register) + "\n", encoding="utf-8", newline="\n")
    register_path.with_suffix(".csv").write_text(export_csv(register), encoding="utf-8", newline="")
    register_path.with_suffix(".md").write_text(
        export_markdown(register), encoding="utf-8", newline="\n"
    )


def _save_manifests(manifests: Iterable[tuple[Path, GenerationManifest]]) -> None:
    for path, manifest in manifests:
        if manifest.files:
            path.parent.mkdir(parents=True, exist_ok=True)
            _replace_file(
                path,
                (
                    json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
                ).encode("utf-8"),
            )


def run_conversion(
    output_root: Path,
    input_root: Path,
    configured_strategy: str,
    report_ids: list[str] | None = None,
    schema_path: Path | None = None,
    accept_overwrite: bool = False,
    language: str | None = None,
    default_page_size: str | None = None,
    profiles: dict[str, str] | None = None,
    pbir_schema_folder: Path | None = None,
) -> dict[str, Any]:
    """Convert the planned reports and return a summary."""
    gate = plan_status(output_root, input_root)
    if not gate["plan_valid"]:
        raise ConversionGateError(list(gate["reason_codes"]))
    plan = load_plan(output_root)
    selected = _ordered_selection(plan, report_ids)
    empty_counts = {"reports_converted": 0, "reports_failed": 0, "reports_skipped": 0}
    if plan.database_strategy != configured_strategy:
        return {
            "command": "convert",
            "status": "needs_attention",
            "reason_codes": ["PLAN_STRATEGY_CHANGED"],
            "counts": empty_counts,
        }
    if plan.database_strategy not in SUPPORTED_STRATEGIES:
        return {
            "command": "convert",
            "status": "needs_attention",
            "reason_codes": ["DATABASE_HANDOFF_REQUIRED"],
            "counts": empty_counts,
        }
    reason_codes: list[str] = []
    schema: Any = None
    if schema_path is None:
        reason_codes.append("RDL_SCHEMA_NOT_AVAILABLE")
    else:
        try:
            schema = load_schema(schema_path)
        except ValueError:
            reason_codes.append("RDL_SCHEMA_UNREADABLE")
    plan_reports = {item.report_id: item for item in plan.reports}
    interactive = any(
        plan_reports[report_id].target in INTERACTIVE_TARGETS
        and not plan_reports[report_id].excluded
        for report_id in selected
        if report_id in plan_reports
    )
    if interactive and pbir_schema_folder is None:
        reason_codes.append("PBIR_SCHEMA_NOT_AVAILABLE")
    schemas = JsonSchemaStore(pbir_schema_folder) if pbir_schema_folder is not None else None
    covered: dict[str, set[str]] = {}
    for source in plan.covered_sources:
        if source.sha256:
            covered.setdefault(source.report_id, set()).add(source.sha256)
    paginated_root = output_root / PAGINATED_DIRECTORY
    manifest_path = paginated_root / MANIFEST_NAME
    manifest = (
        _load_model(
            manifest_path,
            GenerationManifest,
            "The generation manifest is invalid; restore it or remove it to regenerate",
        )
        if manifest_path.is_file()
        else GenerationManifest()
    )
    projects_root = output_root / PROJECTS_DIRECTORY
    project_manifest_path = projects_root / MANIFEST_NAME
    project_manifest = (
        _load_model(
            project_manifest_path,
            GenerationManifest,
            "The project generation manifest is invalid; restore it or remove it to regenerate",
        )
        if project_manifest_path.is_file()
        else GenerationManifest()
    )
    context = _Context(
        output_root=output_root,
        database_strategy=plan.database_strategy,
        schema=schema,
        schemas=schemas,
        manifest=manifest,
        project_manifest=project_manifest,
        accept_overwrite=accept_overwrite,
    )
    manifests = ((manifest_path, manifest), (project_manifest_path, project_manifest))
    reports_root = output_root / "migration-reports"
    store = WorkItemStore(reports_root / ".migration-state.json")
    outcomes: list[_Outcome] = []
    traces: dict[str, ConversionTrace] = {}
    projects: dict[str, ProjectTrace] = {}
    stems = inventory_names(output_root)
    for report_id in selected:
        plan_report = plan_reports.get(report_id)
        try:
            converted = _convert_report(
                report_id,
                plan_report,
                covered.get(report_id, set()),
                context,
                stems.get(report_id),
                GenerationOptions(
                    language=language,
                    default_page_size=default_page_size,
                    profile=(profiles or {}).get(report_id, "faithful"),
                    profile_chosen=report_id in (profiles or {}),
                ),
            )
        except OSError:
            converted = _Converted(
                _Outcome(report_id, "failed", ["OUTPUT_WRITE_FAILED"]),
                note=(
                    "Conversion failed: a generated file could not be written, usually because "
                    "it is open in another program. Close it and convert the report again."
                ),
            )
        # Saved after every report, so an interrupted run never mistakes its own files for
        # edited ones.
        _save_manifests(manifests)
        outcome = converted.outcome
        outcomes.append(outcome)
        if converted.trace is not None:
            traces[report_id] = converted.trace
        if converted.project is not None:
            projects[report_id] = converted.project
        section = _conversion_section(
            outcome,
            converted.trace,
            plan_report,
            converted.note,
            stems.get(report_id),
            converted.project,
        )
        if not _update_report_section(reports_root, report_id, section, stems):
            outcome.reason_codes.append("MIGRATION_REPORT_MISSING")
        if outcome.status != "skipped":
            _mark_conversion(
                store, report_id, None if outcome.status == "done" else outcome.reason_codes[0]
            )
    _update_register(reports_root / "register.json", outcomes, traces, projects)
    statuses = Counter(outcome.status for outcome in outcomes)
    project_statuses = Counter(outcome.project_status for outcome in outcomes)
    components: Counter[str] = Counter()
    project_components: Counter[str] = Counter()
    for outcome in outcomes:
        components.update(outcome.counts)
        project_components.update(outcome.project_counts)
    return {
        "command": "convert",
        "status": "needs_attention" if statuses["failed"] else "ready",
        "report_ids": [outcome.report_id for outcome in outcomes if outcome.status == "done"],
        "report_names": {
            outcome.report_id: stems.get(outcome.report_id, outcome.report_id)
            for outcome in outcomes
        },
        "reason_codes": sorted(set(reason_codes)),
        "counts": {
            "reports_converted": statuses["done"],
            "reports_failed": statuses["failed"],
            "reports_skipped": statuses["skipped"],
            "components_auto": components["auto"],
            "components_manual": components["manual"],
            "components_unsupported": components["unsupported"],
            "check_errors": sum(outcome.check_errors for outcome in outcomes),
            "check_warnings": sum(outcome.check_warnings for outcome in outcomes),
            "files_protected": sum(outcome.protected for outcome in outcomes),
            "projects_converted": project_statuses["done"] + project_statuses["protected"],
            "projects_failed": project_statuses["failed"],
            "project_components_auto": project_components["auto"],
            "project_components_manual": project_components["manual"],
            "project_components_unsupported": project_components["unsupported"],
        },
        "feature_codes": sorted({code for outcome in outcomes for code in outcome.feature_codes}),
        "reports": [outcome.agent_view() for outcome in outcomes],
    }
