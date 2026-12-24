"""Deterministic complexity scoring and target recommendations."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from ora2pbi import __version__
from ora2pbi.assessment.config import DEFAULT_WEIGHTS, AssessmentConfig, TargetOverride
from ora2pbi.discovery.models import InventoryDocument, InventoryReport
from ora2pbi.naming import (
    migration_report_path,
    report_names,
    suggests_data_extract,
    with_names,
)
from ora2pbi.register import (
    MigrationRegister,
)
from ora2pbi.register import (
    export_csv as export_register_csv,
)
from ora2pbi.register import (
    export_json as export_register_json,
)
from ora2pbi.register import (
    export_markdown as export_register_markdown,
)
from ora2pbi.state import InvalidTransition, WorkItemStore, WorkStatus

_BLOCKERS = {
    "ORA_SRW_DO_SQL_DML",
    "ORA_SRW_USER_EXIT",
    "ORA_HOST_CALL",
    "ORA_JAVA_IMPORT",
    "ORA_OLE_OBJECT",
    "ORA_WEB_LAYOUT_ONLY",
}
_UNSUPPORTED_CODES = _BLOCKERS | {
    "ORA_SRW_RUN_REPORT",
    "ORA_BETWEEN_PAGES_TRIGGER",
    "ORA_PARAMETER_FORM",
}
_UNASSESSABLE = {
    "needs_extraction": "ASSESSMENT_NEEDS_EXTRACTION",
    "inventory_only": "ASSESSMENT_INVENTORY_ONLY",
    "invalid_xml": "ASSESSMENT_PARSE_FAILED",
    "stale": "ASSESSMENT_SOURCE_STALE",
}
_FEATURE_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,31}$")
_GROUP_SEGMENT = re.compile(r"(?:^|/)group(?:\[|/|$)", re.IGNORECASE)
_SQL_OR_SIDE_EFFECT = re.compile(
    r"\b(?:SELECT|INSERT|UPDATE|DELETE|MERGE|COMMIT|ROLLBACK|"
    r"EXECUTE\s+IMMEDIATE|OPEN\s+\w+\s+FOR|LOOP|WHILE|FOR\s+\w+\s+IN)\b",
    re.IGNORECASE,
)
_PRINT_NAME = re.compile(
    r"(?<![A-Za-z0-9])(?:invoice|statement|regulatory|compliance|print|letter)(?![A-Za-z0-9])",
    re.I,
)
_ANALYTIC_NAME = re.compile(
    r"(?<![A-Za-z0-9])(?:executive|dashboard|kpi|analytical|analysis|exploratory)(?![A-Za-z0-9])",
    re.I,
)

_AUTO_CODES = {
    "ORA_BIND_PARAMETER",
    "ORA_USER_PARAMETER",
    "ORA_PARAMETER",
    "ORA_LIST_OF_VALUES",
    "ORA_LIST_OF_VALUES_QUERY",
    "ORA_GROUP",
    "ORA_FIELD",
    "ORA_DATA_ITEM",
    "ORA_BOILERPLATE",
    "ORA_FRAME",
    "ORA_REPEATING_FRAME",
    "ORA_PAPER_LAYOUT",
    "ORA_PAGE_HEADER",
    "ORA_PAGE_FOOTER",
    "ORA_SUMMARY_REGULAR",
    "ORA_FORMULA_SIMPLE",
    "ORA_FORMAT_TRIGGER_SIMPLE",
}
_ASSISTED_CODES = {
    "ORA_FORMULA_COMPLEX",
    "ORA_SUMMARY_PAGE_RESET",
    "ORA_SUMMARY_PERCENT_TOTAL",
    "ORA_PLACEHOLDER_COLUMN",
    "ORA_MATRIX",
    "ORA_CROSS_PRODUCT",
    "ORA_ACROSS_PRINT_DIRECTION",
    "ORA_DATA_LINK",
    # A query bind to another query's column is an implicit master-detail link.
    "ORA_BIND_COLUMN_REFERENCE",
    "ORA_PAGE_BREAK",
    "ORA_CHART",
    "ORA_SUBREPORT",
    "ORA_DRILL_LINK",
    "ORA_IMAGE",
    "ORA_ANCHOR",
    "ORA_FORMAT_TRIGGER_COMPLEX",
    "ORA_SRW_DO_SQL",
    "ORA_QUERY_PARSE_UNCERTAIN",
    "UNKNOWN_XML_ELEMENT",
}
_MANUAL_CODES = {
    "ORA_LEXICAL_PARAMETER",
    "ORA_VALIDATION_TRIGGER",
    "ORA_REPORT_TRIGGER",
    "ORA_BETWEEN_PAGES_TRIGGER",
    "ORA_PROGRAM_UNIT",
    "ORA_ATTACHED_LIBRARY",
    "ORA_DISTRIBUTION",
    "ORA_BURSTING",
    "ORA_SYSTEM_PARAMETER",
    "ORA_PRINT_DESTINATION",
}


class FactorScore(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor: str
    count: int
    points: float


class AssessmentResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    report_id: str
    source_report_name: str
    source_relative_path: str
    source_file_hash: str
    excluded: bool = False
    status: str
    assessable: bool
    not_assessable_code: str | None = None
    score: float | None = None
    band: str
    factors: list[FactorScore]
    blockers: list[str]
    unsupported_features: list[str]
    manual_action_codes: list[str]
    automation: dict[str, int]
    automation_assumption_codes: list[str]
    database_dependencies: dict[str, int]
    business_logic_dependencies: dict[str, int]
    consolidation: dict[str, list[str]]
    recommended_target: str
    selected_target: str
    recommendation_code: str
    selection_code: str
    override_reason: str | None = None
    dashboard_requested: bool
    assumptions: list[str]
    effort: dict[str, str]


def _feature_counts(report: InventoryReport) -> dict[str, int]:
    return {item.code: item.count for item in report.features}


def _max_group_depth(report: InventoryReport) -> int:
    locations = next((item.locations for item in report.features if item.code == "ORA_GROUP"), [])
    return max(
        (len(_GROUP_SEGMENT.findall(location.element_path)) for location in locations),
        default=0,
    )


def _factor_counts(report: InventoryReport) -> dict[str, int]:
    features = _feature_counts(report)
    formula_count = features.get("ORA_FORMULA_COLUMN", 0)
    simple = features.get("ORA_FORMULA_SIMPLE", 0)
    complex_count = features.get("ORA_FORMULA_COMPLEX", 0)
    unclassified_formulas = max(0, formula_count - simple - complex_count)
    summaries = features.get("ORA_SUMMARY_COLUMN", 0)
    regular_summaries = features.get("ORA_SUMMARY_REGULAR", 0)
    special_summaries = features.get("ORA_SUMMARY_PAGE_RESET", 0) + features.get(
        "ORA_SUMMARY_PERCENT_TOTAL", 0
    )
    unclassified_summaries = max(0, summaries - regular_summaries - special_summaries)
    simple_formats = features.get("ORA_FORMAT_TRIGGER_SIMPLE", 0)
    complex_formats = features.get("ORA_FORMAT_TRIGGER_COMPLEX", 0)
    all_formats = features.get("ORA_FORMAT_TRIGGER", 0)
    unclassified_formats = max(0, all_formats - simple_formats - complex_formats)

    return {
        "extra_query": max(0, len(report.queries) - 1),
        "data_link": features.get("ORA_DATA_LINK", 0),
        "extra_group_level": max(0, _max_group_depth(report) - 1),
        "simple_formula": simple,
        "complex_formula": complex_count + unclassified_formulas,
        "regular_summary": regular_summaries + unclassified_summaries,
        "page_or_percent_summary": special_summaries,
        "placeholder": features.get("ORA_PLACEHOLDER_COLUMN", 0),
        "lexical_parameter": features.get("ORA_LEXICAL_PARAMETER", 0),
        "parameter_validation_trigger": features.get("ORA_VALIDATION_TRIGGER", 0),
        "report_trigger": features.get("ORA_REPORT_TRIGGER", 0),
        "between_pages_trigger": features.get("ORA_BETWEEN_PAGES_TRIGGER", 0),
        "simple_format_trigger": simple_formats,
        "complex_format_trigger": complex_formats + unclassified_formats,
        "program_unit": features.get("ORA_PROGRAM_UNIT", 0),
        "attached_library": features.get("ORA_ATTACHED_LIBRARY", 0),
        "matrix": features.get("ORA_MATRIX", 0) + features.get("ORA_CROSS_PRODUCT", 0),
        "across_direction": features.get("ORA_ACROSS_PRINT_DIRECTION", 0),
        # The XML census has no fidelity metric; every anchor is conservatively
        # treated as potentially heavy until a later phase can inspect layout geometry.
        "heavy_anchor": features.get("ORA_ANCHOR", 0),
        "chart": features.get("ORA_CHART", 0),
        "subreport": features.get("ORA_SUBREPORT", 0),
        "drillthrough": features.get("ORA_DRILL_LINK", 0),
        "distribution": features.get("ORA_DISTRIBUTION", 0) + features.get("ORA_BURSTING", 0),
    }


def score_report(
    report: InventoryReport, config: AssessmentConfig
) -> tuple[float, list[FactorScore], list[str]]:
    counts = _factor_counts(report)
    factors = [
        FactorScore(
            factor=factor,
            count=counts[factor],
            points=round(counts[factor] * config.weights[factor], 2),
        )
        for factor in DEFAULT_WEIGHTS
    ]
    assumptions = []
    feature_counts = _feature_counts(report)
    if feature_counts.get("ORA_FORMULA_COLUMN", 0) > (
        feature_counts.get("ORA_FORMULA_SIMPLE", 0) + feature_counts.get("ORA_FORMULA_COMPLEX", 0)
    ):
        assumptions.append("ASSUME_FORMULA_COMPLEX")
    if feature_counts.get("ORA_ANCHOR", 0):
        assumptions.append("ASSUME_ANCHOR_HEAVY")
    if feature_counts.get("ORA_SUMMARY_COLUMN", 0) > (
        feature_counts.get("ORA_SUMMARY_REGULAR", 0)
        + feature_counts.get("ORA_SUMMARY_PAGE_RESET", 0)
        + feature_counts.get("ORA_SUMMARY_PERCENT_TOTAL", 0)
    ):
        assumptions.append("ASSUME_SUMMARY_REGULAR")
    if feature_counts.get("ORA_FORMAT_TRIGGER", 0) > (
        feature_counts.get("ORA_FORMAT_TRIGGER_SIMPLE", 0)
        + feature_counts.get("ORA_FORMAT_TRIGGER_COMPLEX", 0)
    ):
        assumptions.append("ASSUME_FORMAT_COMPLEX")
    return round(sum(item.points for item in factors), 2), factors, assumptions


def _band(score: float, config: AssessmentConfig) -> str:
    limits = config.band_thresholds
    if score <= limits["low_max"]:
        return "low"
    if score <= limits["medium_max"]:
        return "medium"
    if score <= limits["high_max"]:
        return "high"
    return "very_high"


def _blockers(report: InventoryReport) -> list[str]:
    features = _feature_counts(report)
    return sorted(code for code in _BLOCKERS if features.get(code, 0) > 0)


def _recommend_target(
    report: InventoryReport, default_target: str, config: AssessmentConfig
) -> tuple[str, str]:
    features = _feature_counts(report)
    name = report.source_report_name
    field_count = max(features.get("ORA_FIELD", 0), features.get("ORA_DATA_ITEM", 0))
    paginated_signals: list[str] = []
    interactive_signals: list[str] = []

    if suggests_data_extract(name):
        # Users open an extract as data, so another word in its name, such as KPI, or a
        # summary column does not make it an interactive report.
        return "paginated", "TARGET_EXTRACT_NAME"
    if _PRINT_NAME.search(name):
        paginated_signals.append("TARGET_PRINT_NAME")
    if any(
        features.get(code, 0)
        for code in (
            "ORA_PAPER_LAYOUT",
            "ORA_PAGE_HEADER",
            "ORA_PAGE_FOOTER",
            "ORA_PAGE_BREAK",
            "ORA_PRINT_DESTINATION",
        )
    ):
        paginated_signals.append("TARGET_PRINT_LAYOUT")
    if features.get("ORA_ANCHOR", 0):
        paginated_signals.append("TARGET_FIXED_POSITIONING")
    if field_count >= config.target_rules.many_columns_min:
        paginated_signals.append("TARGET_MANY_COLUMNS")

    if features.get("ORA_CHART", 0):
        interactive_signals.append("TARGET_ANALYTIC_CHART")
    if _ANALYTIC_NAME.search(name):
        interactive_signals.append("TARGET_ANALYTIC_NAME")
    if features.get("ORA_DRILL_LINK", 0):
        interactive_signals.append("TARGET_ANALYTIC_DRILLDOWN")
    if features.get("ORA_SUMMARY_COLUMN", 0) and field_count <= config.target_rules.few_columns_max:
        interactive_signals.append("TARGET_SUMMARY_FEW_COLS")

    if paginated_signals and interactive_signals:
        return "both", "TARGET_MIXED_SIGNALS"
    if paginated_signals:
        return "paginated", sorted(paginated_signals)[0]
    if interactive_signals:
        return "interactive", sorted(interactive_signals)[0]
    return default_target, "TARGET_DEFAULT_INCONCLUSIVE"


def _automation_counts(
    report: InventoryReport, database_strategy: str
) -> tuple[dict[str, int], list[str]]:
    counts = {"auto": 0, "assisted": 0, "manual": 0, "unsupported": 0}
    assumptions: set[str] = set()
    features = _feature_counts(report)
    derived_features = {
        "ORA_FORMULA_COLUMN": (
            features.get("ORA_FORMULA_SIMPLE", 0) + features.get("ORA_FORMULA_COMPLEX", 0),
            "assisted",
        ),
        "ORA_SUMMARY_COLUMN": (
            features.get("ORA_SUMMARY_REGULAR", 0)
            + features.get("ORA_SUMMARY_PAGE_RESET", 0)
            + features.get("ORA_SUMMARY_PERCENT_TOTAL", 0),
            "auto",
        ),
        "ORA_FORMAT_TRIGGER": (
            features.get("ORA_FORMAT_TRIGGER_SIMPLE", 0)
            + features.get("ORA_FORMAT_TRIGGER_COMPLEX", 0),
            "assisted",
        ),
    }
    for code, count in features.items():
        if count <= 0:
            continue
        if code in derived_features:
            classified, default_bucket = derived_features[code]
            remaining = max(0, count - classified)
            counts[default_bucket] += remaining
            if remaining:
                assumptions.add("ASSUME_UNKNOWN_COMPONENT_ASSISTED")
            continue
        if code in _UNSUPPORTED_CODES:
            bucket = "unsupported"
        elif code == "ORA_QUERY":
            bucket = "auto" if database_strategy == "oracle-retained" else "assisted"
        elif code in _AUTO_CODES:
            bucket = "auto"
        elif code in _ASSISTED_CODES:
            bucket = "assisted"
        elif code in _MANUAL_CODES:
            bucket = "manual"
        else:
            bucket = "assisted"
            assumptions.add("ASSUME_UNKNOWN_COMPONENT_ASSISTED")
        counts[bucket] += count
    # Each query is a component even where an older inventory omitted ORA_QUERY.
    if not _feature_counts(report).get("ORA_QUERY") and report.queries:
        bucket = "auto" if database_strategy == "oracle-retained" else "assisted"
        counts[bucket] += len(report.queries)
    counts["manual"] += sum(finding.code == "UNKNOWN_XML_ELEMENT" for finding in report.findings)
    return counts, sorted(assumptions)


def _database_dependencies(report: InventoryReport, database_strategy: str) -> dict[str, int]:
    unresolved = {table for query in report.queries for table in query.unresolved_tables}
    resolved = {
        table
        for query in report.queries
        for table in query.table_references
        if table not in set(query.unresolved_tables)
    }
    return {
        "queries": len(report.queries),
        "resolved_catalogue_objects": len(resolved),
        "unresolved_catalogue_objects": len(unresolved),
        "queries_requiring_handoff": (
            len(report.queries) if database_strategy != "oracle-retained" else 0
        ),
    }


def _business_logic_dependencies(report: InventoryReport) -> dict[str, int]:
    features = _feature_counts(report)
    return {
        "program_units": features.get("ORA_PROGRAM_UNIT", 0),
        "formulas": features.get("ORA_FORMULA_COLUMN", 0),
        "triggers": sum(value for code, value in features.items() if "TRIGGER" in code),
        "attached_libraries": features.get("ORA_ATTACHED_LIBRARY", 0),
    }


def _consolidation_groups(reports: list[InventoryReport]) -> dict[str, dict[str, list[str]]]:
    exact: dict[str, set[str]] = defaultdict(set)
    near: dict[str, set[str]] = defaultdict(set)
    query_names: dict[str, set[str]] = defaultdict(set)
    tables: dict[str, set[str]] = defaultdict(set)
    for report in reports:
        if report.duplicate_of:
            exact[report.duplicate_of].add(report.report_id)
        for duplicate in report.near_duplicate_of:
            near[report.report_id].add(duplicate)
        for query in report.queries:
            if not query.name.upper().startswith("QUERY_"):
                query_names[query.name.casefold()].add(report.report_id)
            for table in query.table_references:
                tables[table.casefold()].add(report.report_id)
    return {
        report.report_id: {
            "exact_duplicates": sorted(
                ({report.duplicate_of} if report.duplicate_of else set())
                | exact.get(report.report_id, set())
            ),
            "near_duplicates": sorted(near.get(report.report_id, set())),
            "shared_query_reports": sorted(
                set().union(
                    *(
                        ids
                        for ids in query_names.values()
                        if report.report_id in ids and len(ids) > 1
                    )
                )
                - {report.report_id}
            ),
            "shared_table_reports": sorted(
                set().union(
                    *(ids for ids in tables.values() if report.report_id in ids and len(ids) > 1)
                )
                - {report.report_id}
            ),
        }
        for report in reports
    }


def _manual_actions(report: InventoryReport, blockers: list[str]) -> list[str]:
    features = _feature_counts(report)
    codes = {
        code
        for code, count in features.items()
        if count > 0
        and (code in _MANUAL_CODES or code in _ASSISTED_CODES or code in _UNSUPPORTED_CODES)
    }
    codes.update(blockers)
    if any(query.lexical_parameters for query in report.queries):
        codes.add("ORA_LEXICAL_PARAMETER")
    if any(query.unresolved_tables for query in report.queries):
        codes.add("DATABASE_OBJECT_UNRESOLVED")
    if any(finding.code == "UNKNOWN_XML_ELEMENT" for finding in report.findings):
        codes.add("UNKNOWN_XML_ELEMENT")
    return sorted(codes)


def assess_inventory(
    inventory: InventoryDocument,
    config: AssessmentConfig,
    default_target: str,
    database_strategy: str,
    selected_ids: set[str] | None = None,
    target_overrides: list[TargetOverride] | None = None,
    stated_target: str | None = None,
) -> dict[str, AssessmentResult]:
    inventory_ids = {report.report_id for report in inventory.reports}
    overrides = {item.report_id: item for item in target_overrides or []}
    if set(overrides) - inventory_ids:
        raise ValueError("A target override references a report ID missing from the inventory")
    reports = [
        report
        for report in inventory.reports
        if selected_ids is None or report.report_id in selected_ids
    ]
    unknown_ids = (selected_ids or set()) - {report.report_id for report in inventory.reports}
    if unknown_ids:
        raise ValueError("One or more requested report IDs are not in the inventory")
    consolidation = _consolidation_groups(reports)
    result: dict[str, AssessmentResult] = {}
    for report in reports:
        not_assessable_code = _UNASSESSABLE.get(report.status)
        assessable = not_assessable_code is None
        score: float | None = None
        factors: list[FactorScore] = []
        assumptions: list[str] = []
        blockers = _blockers(report)
        unsupported = sorted(
            {
                code
                for code, count in _feature_counts(report).items()
                if count > 0 and (code in _UNSUPPORTED_CODES or code.startswith("UNKNOWN_"))
            }
        )
        if any(finding.code == "UNKNOWN_XML_ELEMENT" for finding in report.findings):
            unsupported.append("UNKNOWN_XML_ELEMENT")
            unsupported.sort()
        automation, automation_assumptions = _automation_counts(report, database_strategy)
        if assessable:
            score, factors, assumptions = score_report(report, config)
            band = "unsupported_redesign" if blockers else _band(score, config)
        else:
            band = "not_assessable"
        recommended_target, recommendation_code = _recommend_target(report, default_target, config)
        override = overrides.get(report.report_id)
        selected_target: str
        if override and override.target:
            selected_target, selection_code = override.target, "TARGET_OVERRIDE"
        elif stated_target is not None:
            selected_target, selection_code = stated_target, "TARGET_STATED_FOR_ALL_REPORTS"
        else:
            selected_target, selection_code = recommended_target, recommendation_code
        dashboard_requested = bool(override and override.dashboard_requested)
        if override and override.target:
            assumptions.append("TARGET_OVERRIDE_CONFIGURED")
        if dashboard_requested:
            assumptions.append("DASHBOARD_REQUESTED_SERVICE_PHASE")
        assumptions.extend(automation_assumptions)
        if not_assessable_code:
            assumptions.append(not_assessable_code)
        result[report.report_id] = AssessmentResult(
            report_id=report.report_id,
            source_report_name=report.source_report_name,
            source_relative_path=report.source_relative_path,
            source_file_hash=report.source_file_hash,
            excluded=report.excluded,
            status="ready" if assessable else "not_assessable",
            assessable=assessable,
            not_assessable_code=not_assessable_code,
            score=score,
            band=band,
            factors=factors,
            blockers=blockers,
            unsupported_features=unsupported,
            manual_action_codes=_manual_actions(report, blockers),
            automation=automation,
            automation_assumption_codes=automation_assumptions,
            database_dependencies=_database_dependencies(report, database_strategy),
            business_logic_dependencies=_business_logic_dependencies(report),
            consolidation=consolidation[report.report_id],
            recommended_target=recommended_target,
            selected_target=selected_target,
            recommendation_code=recommendation_code,
            selection_code=selection_code,
            override_reason=override.reason if override else None,
            dashboard_requested=dashboard_requested,
            assumptions=sorted(set(assumptions)),
            effort={
                "status": "not_estimated",
                "reason_code": "EFFORT_NOT_ESTIMATED",
            },
        )
    return result


def _assessment_markdown(results: dict[str, AssessmentResult]) -> str:
    lines = [
        "# Oracle Reports assessment",
        "",
        (
            "Complexity points are rubric scores, not effort estimates. "
            "Initial weights require pilot calibration."
        ),
        "",
        "| Report | Status | Score | Band | Recommended | Selected |",
        "| --- | --- | ---: | --- | --- | --- |",
    ]
    for item in results.values():
        lines.append(
            f"| {item.report_id} | {item.status} | "
            f"{item.score if item.score is not None else 'Not assessed'} | {item.band} | "
            f"{item.recommended_target} | {item.selected_target} |"
        )
    for item in results.values():
        lines.extend(
            [
                "",
                f"## {item.report_id}",
                "",
                f"- **Assessment status:** {item.status}",
                f"- **Source:** `{_markdown_literal(item.source_relative_path)}`",
                f"- **Complexity:** {item.score if item.score is not None else 'Not assessed'} "
                f"({item.band})",
                f"- **Target:** {item.selected_target} "
                f"(`{item.selection_code}`; recommendation `{item.recommendation_code}`)",
                f"- **Dashboard requested:** {'Yes' if item.dashboard_requested else 'No'}",
                "- **Effort:** Not estimated; ora2pbi has no calibrated effort model.",
            ]
        )
        if item.not_assessable_code:
            lines.append(f"- **Not assessable reason:** `{item.not_assessable_code}`")
        if item.override_reason:
            lines.append(f"- **Override/request reason:** {_markdown_text(item.override_reason)}")
        lines.extend(
            [
                "",
                "### Scoring breakdown",
                "",
                "| Factor | Count | Points |",
                "| --- | ---: | ---: |",
            ]
        )
        lines.extend(
            f"| {factor.factor} | {factor.count} | {factor.points:g} |" for factor in item.factors
        )
        lines.extend(
            [
                "",
                "### Automation feasibility (component counts)",
                "",
                "| Auto | Assisted | Manual | Unsupported |",
                "| ---: | ---: | ---: | ---: |",
                "| {auto} | {assisted} | {manual} | {unsupported} |".format(**item.automation),
                "",
                f"- **Blockers:** {', '.join(item.blockers) or 'None detected'}",
                "- **Unsupported feature codes:** "
                f"{', '.join(item.unsupported_features) or 'None detected'}",
                "- **Manual action codes:** "
                f"{', '.join(item.manual_action_codes) or 'None identified'}",
                f"- **Assumptions:** {', '.join(item.assumptions) or 'None'}",
                _json_markdown_line("Database dependencies", item.database_dependencies),
                _json_markdown_line(
                    "Business-logic dependencies", item.business_logic_dependencies
                ),
                _json_markdown_line("Consolidation opportunities", item.consolidation),
            ]
        )
    return "\n".join(lines) + "\n"


def _assessment_csv(results: dict[str, AssessmentResult]) -> str:
    columns = (
        "report_id",
        "report_name",
        "status",
        "score",
        "band",
        "recommended_target",
        "selected_target",
        "recommendation_code",
        "selection_code",
        "blockers",
        "unsupported_features",
        "manual_action_codes",
        "automation",
        "factors",
    )
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=columns)
    writer.writeheader()
    for result in results.values():
        data = result.model_dump(mode="json")
        writer.writerow(
            {
                "report_id": data["report_id"],
                "report_name": data["source_report_name"],
                "status": data["status"],
                "score": data["score"],
                "band": data["band"],
                "recommended_target": data["recommended_target"],
                "selected_target": data["selected_target"],
                "recommendation_code": data["recommendation_code"],
                "selection_code": data["selection_code"],
                "blockers": json.dumps(data["blockers"]),
                "unsupported_features": json.dumps(data["unsupported_features"]),
                "manual_action_codes": json.dumps(data["manual_action_codes"]),
                "automation": json.dumps(data["automation"], sort_keys=True),
                "factors": json.dumps(data["factors"], sort_keys=True),
            }
        )
    return stream.getvalue()


def _json_markdown_line(label: str, value: Any) -> str:
    return f"- **{label}:** {json.dumps(value, sort_keys=True)}"


def _markdown_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("`", "\\`").replace("\r", " ").replace("\n", " ")


def _markdown_text(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _update_register(
    results: dict[str, AssessmentResult], register_path: Path, database_strategy: str
) -> None:
    if register_path.exists():
        try:
            register = MigrationRegister.model_validate_json(
                register_path.read_text(encoding="utf-8")
            )
        except (OSError, UnicodeError, ValueError) as exc:
            raise ValueError("Existing migration register is invalid") from exc
    else:
        register = MigrationRegister()
    entries = {item.report_id: item for item in register.reports}
    for result in results.values():
        entry = entries.get(result.report_id)
        if entry is None:
            continue
        entry.complexity = result.band
        entry.complexity_score = result.score
        entry.assessment_status = result.status
        entry.recommended_target = result.recommended_target
        entry.selected_target = result.selected_target
        entry.unsupported_features = result.unsupported_features
        entry.blockers = result.blockers
        entry.manual_actions_required = result.manual_action_codes
        entry.dashboard_requested = result.dashboard_requested
        entry.database_platform = database_strategy
    register_path.parent.mkdir(parents=True, exist_ok=True)
    register_path.write_text(export_register_json(register) + "\n", encoding="utf-8", newline="\n")
    register_path.with_suffix(".csv").write_text(
        export_register_csv(register), encoding="utf-8", newline=""
    )
    register_path.with_suffix(".md").write_text(
        export_register_markdown(register), encoding="utf-8", newline="\n"
    )


def _assessment_findings(result: AssessmentResult, report: InventoryReport) -> list[dict[str, str]]:
    codes = sorted(
        set(result.blockers) | set(result.unsupported_features) | set(result.manual_action_codes)
    )
    findings: list[dict[str, str]] = []
    for code in codes:
        severity = "CRITICAL" if code in result.blockers else "WARNING"
        if code in _BLOCKERS:
            category = "Migration blocker"
            mitigation = (
                "Agree a redesign or supported replacement with the report owner before conversion."
            )
        elif "DATABASE" in code or "QUERY" in code or "LEXICAL" in code:
            category = "Database dependency"
            mitigation = (
                "Review the database dependency and document its supported handoff or "
                "redevelopment approach."
            )
        elif any(token in code for token in ("FORMULA", "TRIGGER", "PROGRAM", "LIBRARY")):
            category = "Business logic"
            mitigation = (
                "Review the business logic and document its mapping or manual redevelopment "
                "decision."
            )
        elif any(token in code for token in ("LAYOUT", "PAGE", "ANCHOR", "FORMAT", "PRINT")):
            category = "Report layout"
            mitigation = (
                "Review the layout requirement and document its target and validation approach."
            )
        elif code.startswith("UNKNOWN_"):
            category = "Unrecognised source construct"
            mitigation = (
                "Have the report owner identify this construct and agree its mapping or "
                "redevelopment."
            )
        else:
            category = "Migration review"
            mitigation = (
                "Review the inventoried construct and document a migration or redevelopment "
                "decision."
            )

        locations = [
            f"{location.element_path}"
            + (f", line {location.line}" if location.line is not None else "")
            for feature in report.features
            if feature.code == code
            for location in feature.locations
        ]
        if not locations:
            locations = [
                f"{finding.location.element_path}"
                + (f", line {finding.location.line}" if finding.location.line is not None else "")
                for finding in report.findings
                if finding.code == code and finding.location is not None
            ]
        if code == "DATABASE_OBJECT_UNRESOLVED" and not locations:
            locations = [
                f"{query.element_path}" + (f", line {query.line}" if query.line is not None else "")
                for query in report.queries
                if query.unresolved_tables
            ]
        location_text = (
            "; ".join(f"`{_markdown_literal(_markdown_text(location))}`" for location in locations)
            if locations
            else "Not recorded by discovery"
        )
        finding_id = f"A-{len(findings) + 1:03d}"
        display_code = _markdown_literal(_markdown_text(code))
        findings.append(
            {
                "id": finding_id,
                "code": code,
                "display_code": display_code,
                "severity": severity,
                "priority": "Must Fix" if severity == "CRITICAL" else "Should Review",
                "category": category,
                "location": location_text,
                "affects": (
                    "Migration cannot proceed without redesign or a supported replacement."
                    if severity == "CRITICAL"
                    else "Manual migration, validation or redesign may be required."
                ),
                "explanation": f"The inventory records feature code `{display_code}`.",
                "mitigation": mitigation,
            }
        )
    return findings


def _update_report_section(
    result: AssessmentResult,
    report: InventoryReport,
    reports_root: Path,
    names: dict[str, str] | None = None,
) -> None:
    marker = "<!-- PHASE:ASSESSMENT -->"
    findings = _assessment_findings(result, report)
    section = [
        marker,
        "## 2. Assessment",
        "",
        "### 2.1 Executive summary",
        "",
        "> ### Executive Summary",
        f"> - **Status:** {result.status}"
        + (f" (`{result.not_assessable_code}`)" if result.not_assessable_code else ""),
        f"> - **Complexity:** "
        f"{result.score if result.score is not None else 'Not assessed'} ({result.band})",
        f"> - **Recommended target:** {result.recommended_target} (`{result.recommendation_code}`)",
        f"> - **Selected target:** {result.selected_target} (`{result.selection_code}`)",
        f"> - **Critical findings:** {sum(item['severity'] == 'CRITICAL' for item in findings)}",
        f"> - **Warnings:** {sum(item['severity'] == 'WARNING' for item in findings)}",
        f"> - **Dashboard requested:** {'Yes' if result.dashboard_requested else 'No'}",
        (
            "> - **Automation components:** "
            f"{result.automation['auto']} Auto, {result.automation['assisted']} Assisted, "
            f"{result.automation['manual']} Manual, "
            f"{result.automation['unsupported']} Unsupported"
        ),
        "> - **Effort:** Not estimated; ora2pbi has no calibrated effort model.",
        "",
        "### 2.2 Findings",
        "",
    ]
    if findings:
        for finding in findings:
            section.extend(
                [
                    f"#### Finding {finding['id']}: {finding['display_code']}",
                    "",
                    "| Field | Value |",
                    "| --- | --- |",
                    f"| **Severity** | {finding['severity']} |",
                    f"| **Category** | {finding['category']} |",
                    f"| **Location** | {finding['location']} |",
                    f"| **Affects** | {finding['affects']} |",
                    "",
                    f"**Explanation:** {finding['explanation']}",
                    "",
                    f"**Mitigation:** {finding['mitigation']}",
                    "",
                ]
            )
    else:
        section.append(
            "No assessment findings were generated from the inventoried review codes. "
            "This does not establish convertibility."
        )
    section.extend(
        [
            "### 2.3 Scoring breakdown",
            "",
            "| Factor | Count | Points |",
            "| --- | ---: | ---: |",
            *(
                [
                    f"| {factor.factor} | {factor.count} | {factor.points:g} |"
                    for factor in result.factors
                ]
                or ["| Not assessable | 0 | - |"]
            ),
            "",
            "### 2.4 Automation feasibility",
            "",
            "| Auto | Assisted | Manual | Unsupported |",
            "| ---: | ---: | ---: | ---: |",
            "| {auto} | {assisted} | {manual} | {unsupported} |".format(**result.automation),
            "",
            "- **Dashboard creation:** "
            f"{'Requested' if result.dashboard_requested else 'Not requested'}; this is a "
            "separate Power BI Service phase.",
            f"- **Assumptions:** {', '.join(result.assumptions) or 'None'}",
            "",
            "### 2.5 Dependencies and consolidation",
            "",
            _json_markdown_line("Database dependencies", result.database_dependencies),
            _json_markdown_line("Business-logic dependencies", result.business_logic_dependencies),
            _json_markdown_line("Consolidation opportunities", result.consolidation),
            "",
            "### 2.6 Assessment action items",
            "",
            "| # | Priority | Finding | Action | Status |",
            "| ---: | --- | --- | --- | --- |",
        ]
    )
    section.extend(
        [
            f"| {index} | {finding['priority']} | {finding['id']} | "
            f"{_markdown_text(finding['mitigation'])} | Open |"
            for index, finding in enumerate(findings, start=1)
        ]
        or ["| - | - | - | No assessment actions identified. | - |"]
    )
    section.append("")
    names = names or {}
    path = migration_report_path(reports_root, result.report_id, names)
    if not path.exists():
        raise ValueError("A consolidated migration report is missing; rerun discover first")
    existing = path.read_text(encoding="utf-8")
    start = existing.find(marker)
    if start < 0:
        raise ValueError("A consolidated migration report lacks its assessment phase marker")
    end = existing.find("<!-- PHASE:", start + len(marker))
    if end < 0:
        end = len(existing)
    path.write_text(
        with_names(existing[:start] + "\n".join(section) + existing[end:], names),
        encoding="utf-8",
        newline="\n",
    )


def _mark_assessment(report_id: str, store: WorkItemStore) -> None:
    key = f"{report_id}:assess"
    item = store.list_items().get(key)
    if item is None or item.get("status") == WorkStatus.PENDING:
        store.claim(report_id, "assess")
        store.complete(report_id, "assess")
    elif item.get("status") == WorkStatus.FAILED:
        store.reset(report_id, "assess")
        store.claim(report_id, "assess")
        store.complete(report_id, "assess")
    elif item.get("status") == WorkStatus.IN_PROGRESS:
        store.complete(report_id, "assess")
    elif item.get("status") != WorkStatus.DONE:
        raise InvalidTransition("Assessment work item has an unsupported status")


def run_assessment(
    output_root: Path,
    config: AssessmentConfig,
    default_target: str,
    database_strategy: str,
    report_ids: list[str] | None = None,
    target_overrides: list[TargetOverride] | None = None,
    stated_target: str | None = None,
) -> dict[str, Any]:
    inventory_path = output_root / "inventory" / "inventory.json"
    try:
        inventory = InventoryDocument.model_validate_json(
            inventory_path.read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError("Discovery inventory is missing or invalid; run discover first") from exc
    selected = set(report_ids) if report_ids else None
    results = assess_inventory(
        inventory,
        config,
        default_target,
        database_strategy,
        selected,
        target_overrides,
        stated_target,
    )
    assessment_dir = output_root / "assessment"
    assessment_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "tool_version": __version__,
        "reports": [item.model_dump(mode="json") for item in results.values()],
    }
    (assessment_dir / "assessment.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )
    (assessment_dir / "assessment.csv").write_text(
        _assessment_csv(results), encoding="utf-8", newline=""
    )
    names = report_names((item.report_id, item.source_report_name) for item in inventory.reports)
    (assessment_dir / "assessment.md").write_text(
        with_names(_assessment_markdown(results), names), encoding="utf-8", newline="\n"
    )
    register_path = output_root / "migration-reports" / "register.json"
    _update_register(results, register_path, database_strategy)
    reports_root = output_root / "migration-reports"
    store = WorkItemStore(reports_root / ".migration-state.json")
    reports_by_id = {report.report_id: report for report in inventory.reports}
    for result in results.values():
        _update_report_section(result, reports_by_id[result.report_id], reports_root, names)
        _mark_assessment(result.report_id, store)
    bands = {
        name: 0
        for name in ("low", "medium", "high", "very_high", "unsupported_redesign", "not_assessable")
    }
    automation = {name: 0 for name in ("auto", "assisted", "manual", "unsupported")}
    targets = {name: 0 for name in ("paginated", "interactive", "both")}
    for result in results.values():
        bands[result.band] += 1
        targets[result.selected_target] += 1
        for kind, count in result.automation.items():
            automation[kind] += count
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "command": "assess",
        "status": "needs_attention" if bands["not_assessable"] else "ready",
        "report_ids": list(results),
        "report_names": {report_id: names.get(report_id, report_id) for report_id in results},
        "counts": {
            "reports_total": len(results),
            **{f"band_{key}": value for key, value in bands.items()},
            **{f"automation_{key}": value for key, value in automation.items()},
            **{f"target_{key}": value for key, value in targets.items()},
            "blockers": sum(bool(item.blockers) for item in results.values()),
            "dashboard_requests": sum(item.dashboard_requested for item in results.values()),
        },
        "feature_codes": sorted(
            {
                code
                for item in results.values()
                for code in (
                    item.blockers
                    + item.unsupported_features
                    + item.manual_action_codes
                    + item.assumptions
                )
            }
        ),
        "assessment_sha256": digest,
        "reports": [
            {
                "report_id": item.report_id,
                "status": item.status,
                "score": item.score,
                "band": item.band,
                "recommended_target": item.recommended_target,
                "selected_target": item.selected_target,
                "reason_codes": sorted(
                    {item.recommendation_code, item.selection_code}
                    | set(item.blockers)
                    | set(item.unsupported_features)
                    | set(item.manual_action_codes)
                ),
                "automation": item.automation,
            }
            for item in results.values()
        ],
    }
