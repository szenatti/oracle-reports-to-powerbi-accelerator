"""The migration summary at output/README.md.

It is regenerated from the engine's own files after every discover, assess, plan
and convert run, so it always describes the current state. It links to every
other Markdown document under output/ and names reports by their Oracle source
file name.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from ora2pbi import __version__
from ora2pbi.config import ConversionConfig
from ora2pbi.naming import report_names, with_names
from ora2pbi.planning.models import describe_target

SUMMARY_NAME = "README.md"
_DOCUMENTS = (
    ("inventory/inventory.md", "Discovery inventory: every source file and report found"),
    ("assessment/assessment.md", "Assessment: complexity scores, bands and targets"),
    ("migration-plan/plan.md", "Migration plan: waves, dependencies, risks and tests"),
    ("migration-reports/register.md", "Migration register: status of every report"),
)
_UNREAD_INPUT = {
    "INPUT_READ_ERROR",
    "DDL_READ_ERROR",
    "DDL_SIZE_LIMIT",
    "CATALOGUE_CSV_READ_ERROR",
    "CATALOGUE_FILE_SIZE_LIMIT",
}
_BANDS = ("low", "medium", "high", "very_high", "unsupported_redesign", "not_assessable")
_CHECKS = {"pass": "Pass", "pass_with_warnings": "Pass, warnings", "fail": "Fail", "not_run": "-"}


def _json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _link(text: str, target: str) -> str:
    label = text.replace("[", "\\[").replace("]", "\\]")
    return f"[{label}](<{target}>)"


def _code(value: str) -> str:
    return "`" + " ".join(value.replace("`", "'").split()) + "`"


def _cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _attention(
    output_root: Path,
    inventory: dict[str, Any],
    reports: list[dict[str, Any]],
    names: dict[str, str],
    assessed: dict[Any, dict[str, Any]],
    entries: dict[Any, dict[str, Any]],
    traces: dict[str, tuple[str, dict[str, Any]]],
    plan: dict[str, Any],
    projects: dict[str, tuple[str, dict[str, Any]]] | None = None,
) -> list[str]:
    """List every problem that stops a report from being migrated, by report name."""

    def named(ids: list[str]) -> str:
        return ", ".join(sorted((names.get(item, item) for item in ids), key=str.casefold))

    by_status: dict[str, list[str]] = {}
    for report in reports:
        by_status.setdefault(str(report.get("status")), []).append(str(report.get("report_id")))
    items: list[str] = []
    checks = (
        ("needs_extraction", "Need XML extracted from RDF; see docs/rdf-extraction.md"),
        ("invalid_xml", "Have XML that could not be read or analysed; extract or export it again"),
        ("inventory_only", "Are .rep runfiles; supply the original .rdf or XML"),
    )
    for status, text in checks:
        if by_status.get(status):
            items.append(f"- **{text}:** {named(by_status[status])}")
    unread = [
        item
        for item in inventory.get("findings", [])
        if isinstance(item, dict) and item.get("code") in _UNREAD_INPUT
    ]
    if unread:
        paths = sorted(
            {
                str(item["location"].get("element_path"))
                for item in unread
                if isinstance(item.get("location"), dict)
            }
        )
        listed = f": {', '.join(_code(path) for path in paths)}" if paths else ""
        items.append(
            f"- **Input that could not be read, so it was not used:** {len(unread)} files or "
            f"folders{listed}; see `inventory/inventory.json`"
        )
    not_assessable = [
        report_id for report_id, item in assessed.items() if item.get("band") == "not_assessable"
    ]
    if not_assessable:
        items.append(f"- **Could not be assessed:** {named(not_assessable)}")
    failed = [
        report_id
        for report_id, entry in entries.items()
        if entry.get("conversion_status") == "failed"
    ]
    if failed:
        items.append(
            f"- **Conversion failed:** {named(failed)}; see section 3 of their migration reports"
        )
    projects = projects or {}
    if traces or projects:
        manual = [
            report_id
            for report_id, (_, trace) in traces.items()
            if trace.get("status_counts", {}).get("manual")
            or trace.get("status_counts", {}).get("unsupported")
        ]
        if manual:
            items.append(
                f"- **Converted with manual work to do:** {named(manual)}; see the Manual "
                "column and section 3 of each migration report"
            )
        project_manual = [
            report_id
            for report_id, (_, trace) in projects.items()
            if trace.get("status_counts", {}).get("manual")
            or trace.get("status_counts", {}).get("unsupported")
        ]
        if project_manual:
            items.append(
                f"- **Interactive reports with manual work to do:** {named(project_manual)}; "
                "see the interactive part of section 3 of their migration reports"
            )
        refresh = [
            report_id
            for report_id, (_, trace) in projects.items()
            if any(
                item.get("code") == "PARAMETER_SET_AT_REFRESH"
                for item in trace.get("findings", [])
            )
        ]
        if refresh:
            items.append(
                f"- **Parameters fixed at refresh:** {named(refresh)}; their Oracle parameters "
                "are set in the semantic model before each refresh, not with slicers"
            )
    def with_code(codes: set[str]) -> list[str]:
        return [
            report_id
            for report_id, (_, trace) in traces.items()
            if codes
            & {
                str(item.get("code"))
                for item in [*trace.get("findings", []), *trace.get("checks", [])]
            }
        ]

    extracts = with_code({"LAYOUT_LOOKS_LIKE_DATA_EXTRACT", "NAME_LOOKS_LIKE_DATA_EXTRACT"})
    if extracts:
        items.append(
            f"- **May be CSV or data extracts:** {named(extracts)}. Their names or paper "
            "layouts suggest it. Ask their users whether they open the output as data, compare "
            "an Oracle CSV, then record `data-extract` or `faithful` for each under "
            "`conversion.profiles` in config/migration.yaml"
        )
    layout = with_code(
        {"PBI_PAGE_ITEM_OUTSIDE_WIDTH", "PBI_ITEMS_OVERLAP", "LAYOUT_OBJECT_SHIFTED",
         "PBI_ITEM_WIDER_THAN_BODY", "PBI_BODY_WIDER_THAN_PAGE"}
    )
    if layout:
        items.append(
            f"- **Layout to check in Report Builder:** {named(layout)}; see the overflow, "
            "overlap and shifted-object warnings in section 3 of their migration reports"
        )
    if with_code({"REPORT_LANGUAGE_DEFAULTED"}):
        items.append(
            "- **No report language set:** en-US formats numbers, currency and dates; set it "
            "with `ora2pbi configure --language`, for example en-AU"
        )
    catalogue = inventory.get("catalogue") or {}
    unresolved = sum(
        len(query.get("unresolved_tables", []))
        for report in reports
        for query in report.get("queries", [])
        if isinstance(query, dict)
    )
    if unresolved and not catalogue.get("object_count"):
        items.append(
            f"- **Database catalogue is empty:** {unresolved} table references could not be "
            "checked; add a dictionary export (docs/database-schema-export.md)"
        )
    elif unresolved:
        missing = sorted(
            {
                str(table)
                for report in reports
                for query in report.get("queries", [])
                if isinstance(query, dict)
                for table in query.get("unresolved_tables", [])
            }
        )
        items.append(
            f"- **Not in the database catalogue:** {unresolved} references to "
            f"{', '.join(missing)}; ask the DBA for their definitions "
            "(docs/database-schema-export.md)"
        )
    if plan:
        from ora2pbi.planning.readiness import plan_status

        current = plan_status(output_root, output_root.parent / "input")
        if not current["plan_valid"]:
            items.append(
                f"- **The plan is out of date** (`{current['reason_codes'][0]}`): rerun discover, "
                "assess and plan"
            )
    return items or ["Nothing needs attention."]


def _conversion_decisions(settings: ConversionConfig | None) -> list[str]:
    if settings is None:
        return []
    language = f"`{settings.language}`" if settings.language else "not set, so `en-US` is used"
    size = settings.default_page_size
    page_size = f"`{size.value}`" if size else "not set, so `letter` is used"
    return [
        f"- **Report language:** {language}",
        f"- **Page size for reports that set none:** {page_size}",
    ]


def write_output_summary(output_root: Path, settings: ConversionConfig | None = None) -> Path:
    """Write output/README.md from the current inventory, assessment, plan and traces.

    ``settings`` holds the decisions that no output file records for every report.
    """
    inventory = _json(output_root / "inventory" / "inventory.json") or {}
    register = _json(output_root / "migration-reports" / "register.json") or {}
    plan = _json(output_root / "migration-plan" / "plan.json") or {}
    assessment = _json(output_root / "assessment" / "assessment.json") or {}
    reports = [item for item in inventory.get("reports", []) if isinstance(item, dict)]
    names = report_names(
        (str(item.get("report_id")), item.get("source_report_name")) for item in reports
    )
    entries = {
        item.get("report_id"): item
        for item in register.get("reports", [])
        if isinstance(item, dict)
    }
    assessed = {
        item.get("report_id"): item
        for item in assessment.get("reports", [])
        if isinstance(item, dict)
    }
    waves = {
        report_id: wave.get("wave")
        for wave in plan.get("waves", [])
        if isinstance(wave, dict)
        for report_id in wave.get("report_ids", [])
    }
    traces: dict[str, tuple[str, dict[str, Any]]] = {}
    paginated = output_root / "paginated-reports"
    for path in sorted(paginated.glob("*.trace.json")) if paginated.is_dir() else []:
        trace = _json(path)
        if trace and isinstance(trace.get("report_id"), str):
            rdl = Path(str(trace.get("rdl_file") or "")).name or path.name[: -len(".trace.json")]
            traces[trace["report_id"]] = (rdl, trace)
    projects: dict[str, tuple[str, dict[str, Any]]] = {}
    project_root = output_root / "powerbi-projects"
    for path in sorted(project_root.glob("*.trace.json")) if project_root.is_dir() else []:
        trace = _json(path)
        if trace and isinstance(trace.get("report_id"), str):
            projects[trace["report_id"]] = (str(trace.get("project_file") or ""), trace)

    statuses = Counter(str(item.get("status")) for item in reports)
    bands = Counter(str(item.get("band")) for item in assessed.values())
    conversion = Counter(str(item.get("conversion_status")) for item in entries.values())
    components: Counter[str] = Counter()
    for _, trace in traces.values():
        components.update(
            {key: value for key, value in trace.get("status_counts", {}).items() if value}
        )

    target = (
        describe_target(plan.get("stated_target"), plan["default_target"])
        if plan.get("default_target")
        else "Not planned yet"
    )
    lines = [
        "# Oracle Reports to Power BI migration summary",
        "",
        f"Generated by ora2pbi {__version__} after the latest discover, assess, plan or "
        "convert run. It is rewritten on every run, so do not edit it.",
        "",
        "## Decisions",
        "",
        f"- **Database strategy:** {plan.get('database_strategy') or 'Not planned yet'}",
        f"- **Report target:** {target}",
        *_conversion_decisions(settings),
        "",
        "## Progress",
        "",
        "| Step | Result |",
        "| --- | --- |",
        f"| Discover | {len(reports)} reports: {statuses.get('discovered', 0)} parsed from XML, "
        f"{statuses.get('needs_extraction', 0)} need XML extraction, "
        f"{statuses.get('invalid_xml', 0)} invalid XML, "
        f"{statuses.get('inventory_only', 0)} inventory only |",
    ]
    if assessed:
        lines.append(
            "| Assess | "
            + ", ".join(
                f"{bands[band]} {band.replace('_', ' ')}" for band in _BANDS if bands.get(band)
            )
            + " |"
        )
    else:
        lines.append("| Assess | Not run |")
    if plan:
        lines.append(
            f"| Plan | Waves: {len(plan.get('waves', []))}; "
            f"quick wins: {len(plan.get('quick_wins', []))}; "
            f"high-risk reports: {len(plan.get('high_risk_reports', []))} |"
        )
    else:
        lines.append("| Plan | Not run |")
    if traces or projects or conversion.get("failed"):
        lines.append(
            f"| Convert | {conversion.get('done', 0)} converted, "
            f"{conversion.get('failed', 0)} failed; {len(traces)} paginated reports and "
            f"{len(projects)} Power BI projects; paginated components: "
            f"{components.get('auto', 0)} auto, {components.get('manual', 0)} manual, "
            f"{components.get('unsupported', 0)} unsupported |"
        )
    else:
        lines.append("| Convert | Not run |")
    lines.extend(
        [
            "| Validate and deploy | Not available yet; static checks are not validation |",
            "",
            "## Needs attention",
            "",
            *_attention(
                output_root, inventory, reports, names, assessed, entries, traces, plan, projects
            ),
            "",
            "## Reports",
            "",
            "| Report | Band | Wave | Target | Conversion | Auto | Manual | Unsupported "
            "| Static checks | Migration report | Paginated report | Power BI project |",
            "| --- | --- | ---: | --- | --- | ---: | ---: | ---: | --- | --- | --- | --- |",
        ]
    )
    for report in sorted(reports, key=lambda item: names[str(item.get("report_id"))].casefold()):
        report_id = str(report.get("report_id"))
        name = names[report_id]
        entry = entries.get(report_id, {})
        result = assessed.get(report_id, {})
        migration = f"migration-{name}.md"
        migration_link = (
            _link(migration, f"migration-reports/{migration}")
            if (output_root / "migration-reports" / migration).is_file()
            else "-"
        )
        rdl_link = "-"
        counts: dict[str, Any] = {}
        checks = "-"
        if report_id in traces:
            rdl, trace = traces[report_id]
            rdl_link = _link(rdl, f"paginated-reports/{rdl}")
            counts = trace.get("status_counts", {})
            levels = trace.get("static_checks", {})
            checks = _CHECKS.get(str(levels.get("L1")), str(levels.get("L1", "-")))
            if levels.get("L0") == "fail":
                checks = "Fail"
        project_link = "-"
        if report_id in projects:
            project_file, project = projects[report_id]
            project_link = _link(Path(project_file).name, project_file)
            if not counts:
                counts = project.get("status_counts", {})
                levels = project.get("static_checks", {})
                checks = _CHECKS.get(str(levels.get("L1")), str(levels.get("L1", "-")))
                if levels.get("L0") == "fail":
                    checks = "Fail"
        conversion_status = entry.get("conversion_status") or "pending"
        cells = (
            name,
            str(result.get("band") or "-").replace("_", " "),
            waves.get(report_id, "-"),
            result.get("selected_target") or "-",
            conversion_status,
            counts.get("auto", "-"),
            counts.get("manual", "-"),
            counts.get("unsupported", "-"),
            checks,
        )
        lines.append(
            "| " + " | ".join(_cell(value) for value in cells)
            + f" | {migration_link} | {rdl_link} | {project_link} |"
        )
    if not reports:
        lines.append("| No reports discovered yet | | | | | | | | | | | |")

    lines.extend(["", "## Documents", ""])
    linked = set()
    for relative, description in _DOCUMENTS:
        if (output_root / relative).is_file():
            lines.append(f"- {_link(relative, relative)}: {description}")
            linked.add(relative)
    others = sorted(
        path.relative_to(output_root).as_posix()
        for path in output_root.rglob("*.md")
        if path.is_file()
        and path.relative_to(output_root).as_posix() not in linked
        and path.relative_to(output_root).as_posix() != SUMMARY_NAME
    )
    migration_reports = [item for item in others if item.startswith("migration-reports/migration-")]
    if migration_reports:
        lines.append(
            f"- Migration reports, one per report ({len(migration_reports)}), "
            "linked in the table above"
        )
    for relative in (item for item in others if item not in migration_reports):
        lines.append(f"- {_link(relative, relative)}")
    lines.extend(
        [
            "",
            "## Next steps for each converted report",
            "",
            "1. Open its paginated report in Power BI Report Builder, or its Power BI project "
            "(`.pbip`) in Power BI Desktop.",
            "2. Set the Oracle net service name in the `OracleSource` data source, or in the "
            "`OracleServer` parameter of the semantic model.",
            "3. Work through the action items in section 3 of its migration report and "
            "replace every `[Manual: \u2026]` placeholder.",
            "4. Compare the output with the Oracle report on a test database.",
            "5. Publish it through an on-premises data gateway with a 64-bit Oracle client.",
            "",
        ]
    )
    path = output_root / SUMMARY_NAME
    output_root.mkdir(parents=True, exist_ok=True)
    path.write_text(with_names("\n".join(lines), names), encoding="utf-8", newline="\n")
    return path
