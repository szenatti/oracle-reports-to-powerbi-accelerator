"""Deterministic migration-wave and execution-plan generation."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from ora2pbi.assessment.engine import AssessmentResult
from ora2pbi.discovery.models import InventoryDocument
from ora2pbi.naming import report_names, with_names
from ora2pbi.planning.models import (
    CoveredSource,
    MigrationPlan,
    MigrationWave,
    PlanDependency,
    PlanReport,
    describe_target,
)
from ora2pbi.state import InvalidTransition, WorkItemStore, WorkStatus

_REPORT_ID = re.compile(r"^RPT-[0-9]{4,8}$")
_VALIDATION_REQUIREMENTS = {
    "L0": "Structural validation: generated artefacts are well formed.",
    "L1": "Compatibility and completeness: all mapped constructs and traceability are checked.",
    "L2": "Query validation: parse and bind queries against an approved replica if available.",
    "L3": "Data reconciliation: compare counts and totals against approved source data or samples.",
    "L4": (
        "Rendered output: compare PDF and XLSX output when service capacity and source PDFs exist."
    ),
    "L5": "Acceptance: obtain report-owner sign-off.",
}


def _read_assessment(path: Path) -> list[AssessmentResult]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        raw_reports = payload["reports"]
        if not isinstance(raw_reports, list):
            raise ValueError
        return [AssessmentResult.model_validate(item) for item in raw_reports]
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("Assessment output is missing or invalid; run assess first") from exc


def _source_manifest(inventory: InventoryDocument) -> list[CoveredSource]:
    file_hashes = {item.relative_path: item.sha256 for item in inventory.files}
    covered = []
    for report in inventory.reports:
        for source_path in sorted(report.source_files):
            covered.append(
                CoveredSource(
                    report_id=report.report_id,
                    source_path=source_path,
                    sha256=file_hashes.get(source_path),
                )
            )
    return covered


def _wave_for(result: AssessmentResult) -> tuple[int | None, str | None]:
    if result.excluded:
        return None, None
    if not result.assessable:
        return None, None
    if result.band == "low" and not result.blockers:
        return 1, "WAVE_QUICK_WINS"
    if result.band in {"low", "medium"} and not result.blockers:
        return 2, "WAVE_STANDARD_SUPPORTED"
    return 3, "WAVE_HIGH_RISK_OR_REDESIGN"


def _report_dependencies(inventory: InventoryDocument) -> list[PlanDependency]:
    source_to_id: dict[str, str] = {}
    for report in inventory.reports:
        source_to_id[report.source_relative_path.casefold()] = report.report_id
        source_to_id[Path(report.source_relative_path).name.casefold()] = report.report_id
        source_to_id[report.source_report_name.casefold()] = report.report_id
        for source in report.source_files:
            source_to_id[source.casefold()] = report.report_id
            source_to_id[Path(source).name.casefold()] = report.report_id
    edges: set[tuple[str, str]] = set()
    for report in inventory.reports:
        for dependency in report.dependencies:
            dependency_id = source_to_id.get(dependency.casefold())
            if dependency_id and dependency_id != report.report_id:
                edges.add((report.report_id, dependency_id))
    return [
        PlanDependency(
            report_id=report_id,
            depends_on_report_id=dependency_id,
            reason_code="REPORT_SOURCE_DEPENDENCY",
        )
        for report_id, dependency_id in sorted(edges)
    ]


def build_plan(
    assessment: list[AssessmentResult],
    inventory: InventoryDocument,
    database_strategy: str,
    default_target: str,
    stated_target: str | None = None,
) -> MigrationPlan:
    inventory_by_id = {item.report_id: item for item in inventory.reports}
    if {item.report_id for item in assessment} != set(inventory_by_id):
        raise ValueError("Assessment and inventory report sets differ; rerun assess")
    dependency_edges = _report_dependencies(inventory)
    dependency_ids: dict[str, set[str]] = defaultdict(set)
    for edge in dependency_edges:
        dependency_ids[edge.report_id].add(edge.depends_on_report_id)

    plans: list[PlanReport] = []
    wave_members: dict[int, list[str]] = defaultdict(list)
    quick_wins: list[str] = []
    high_risk: list[str] = []
    clarifications: list[str] = []
    consolidation: list[str] = []
    manual_redevelopment: list[str] = []
    shared_model_candidates: set[tuple[str, ...]] = set()
    for result in assessment:
        wave, _ = _wave_for(result)
        if wave is not None:
            wave_members[wave].append(result.report_id)
        if wave == 1:
            quick_wins.append(result.report_id)
        if result.blockers or result.band in {"high", "very_high", "unsupported_redesign"}:
            high_risk.append(result.report_id)
        if (
            not result.assessable
            or result.database_dependencies["unresolved_catalogue_objects"]
            or any(
                code in result.manual_action_codes
                for code in (
                    "ORA_LEXICAL_PARAMETER",
                    "UNKNOWN_XML_ELEMENT",
                    "ORA_VALIDATION_TRIGGER",
                    "DATABASE_OBJECT_UNRESOLVED",
                )
            )
        ):
            clarifications.append(result.report_id)
        if result.unsupported_features or result.blockers:
            manual_redevelopment.append(result.report_id)
        if any(
            result.consolidation[key]
            for key in (
                "exact_duplicates",
                "near_duplicates",
                "shared_query_reports",
                "shared_table_reports",
            )
        ):
            consolidation.append(result.report_id)
        for key in ("shared_query_reports", "shared_table_reports"):
            group = tuple(sorted({result.report_id, *result.consolidation[key]}))
            if len(group) > 1:
                shared_model_candidates.add(group)

        testing_levels = ["L0", "L1", "L3", "L5"]
        if database_strategy != "offline-assessment":
            testing_levels.append("L2")
        report_inventory = inventory_by_id[result.report_id]
        if any(
            code in {"ORA_PAPER_LAYOUT", "ORA_PAGE_HEADER", "ORA_PAGE_FOOTER", "ORA_ANCHOR"}
            for code in (feature.code for feature in report_inventory.features)
        ):
            testing_levels.append("L4")
        risk_codes = sorted(set(result.blockers) | set(result.unsupported_features))
        if result.band in {"high", "very_high", "unsupported_redesign"}:
            risk_codes.append(f"COMPLEXITY_{result.band.upper()}")
        if result.database_dependencies["unresolved_catalogue_objects"]:
            risk_codes.append("DATABASE_OBJECT_UNRESOLVED")
        plans.append(
            PlanReport(
                report_id=result.report_id,
                assessment_status=result.status,
                complexity_band=result.band,
                score=result.score,
                target=result.selected_target,
                wave=wave,
                excluded=result.excluded,
                risk_codes=sorted(set(risk_codes)),
                clarification_codes=(
                    result.manual_action_codes if result.report_id in clarifications else []
                ),
                manual_redevelopment_codes=result.manual_action_codes
                if result.report_id in manual_redevelopment
                else [],
                dependencies=sorted(dependency_ids[result.report_id]),
                shared_query_reports=result.consolidation["shared_query_reports"],
                shared_table_reports=result.consolidation["shared_table_reports"],
                testing_levels=testing_levels,
            )
        )

    waves = [
        MigrationWave(wave=number, report_ids=sorted(wave_members[number]), rationale_code=reason)
        for number, reason in (
            (1, "WAVE_QUICK_WINS"),
            (2, "WAVE_STANDARD_SUPPORTED"),
            (3, "WAVE_HIGH_RISK_OR_REDESIGN"),
        )
        if wave_members[number]
    ]
    # Dependencies take precedence over score within a wave; this stable pass
    # preserves order for unrelated reports and breaks cycles deterministically.
    by_wave = {item.report_id: item.wave for item in plans}
    remaining = {item.report_id for item in plans if item.wave is not None and not item.excluded}
    execution_order: list[str] = []
    while remaining:
        ready = sorted(
            report_id for report_id in remaining if not (dependency_ids[report_id] & remaining)
        )
        if not ready:
            ready = [min(remaining)]
        ready.sort(key=lambda report_id: (by_wave.get(report_id) or 99, report_id))
        chosen = ready[0]
        execution_order.append(chosen)
        remaining.remove(chosen)

    testing_requirements = {
        level: [_VALIDATION_REQUIREMENTS[level]] for level in _VALIDATION_REQUIREMENTS
    }
    decisions: list[str] = []
    if database_strategy != "oracle-retained":
        decisions.append("DATABASE_SQL_HANDOFF_REQUIRED")
    if database_strategy == "offline-assessment":
        decisions.append("OFFLINE_ASSESSMENT_LIMITS_QUERY_AND_DATA_VALIDATION")
    decisions.extend(
        ["EFFORT_NOT_ESTIMATED", "DASHBOARD_CREATION_DEFERRED_TO_POWER_BI_SERVICE_PHASE"]
    )
    return MigrationPlan(
        database_strategy=database_strategy,
        default_target=default_target,
        stated_target=stated_target,
        waves=waves,
        dependencies=dependency_edges,
        shared_model_candidates=[list(group) for group in sorted(shared_model_candidates)],
        quick_wins=sorted(quick_wins),
        high_risk_reports=sorted(high_risk),
        business_clarification_reports=sorted(clarifications),
        consolidation_candidates=sorted(consolidation),
        manual_redevelopment_reports=sorted(manual_redevelopment),
        execution_order=execution_order,
        testing_requirements=testing_requirements,
        outstanding_decisions=sorted(set(decisions)),
        reports=sorted(plans, key=lambda item: item.report_id),
        covered_sources=_source_manifest(inventory),
    )


def _plan_markdown(plan: MigrationPlan) -> str:
    lines = [
        "# Oracle Reports to Power BI migration plan",
        "",
        f"- **Database strategy:** `{plan.database_strategy}`",
        f"- **Report target:** {describe_target(plan.stated_target, plan.default_target)}",
        "- **Effort:** Not estimated; ora2pbi has no calibrated effort model.",
        "",
        "## Migration waves",
        "",
    ]
    if plan.waves:
        for wave in plan.waves:
            lines.extend(
                [
                    f"### Wave {wave.wave} (`{wave.rationale_code}`)",
                    "",
                    *[f"- {report_id}" for report_id in wave.report_ids],
                    "",
                ]
            )
    else:
        lines.extend(["No assessable reports are ready for a migration wave.", ""])
    sections = (
        ("Recommended execution order", plan.execution_order),
        ("Quick wins", plan.quick_wins),
        ("High-risk reports", plan.high_risk_reports),
        ("Reports requiring business clarification", plan.business_clarification_reports),
        ("Consolidation candidates", plan.consolidation_candidates),
        ("Reports requiring manual redevelopment", plan.manual_redevelopment_reports),
    )
    for heading, report_ids in sections:
        lines.extend([f"## {heading}", ""])
        lines.extend([f"- {item}" for item in report_ids] or ["- None identified."])
        lines.append("")
    lines.extend(["## Dependencies", ""])
    lines.extend(
        [
            f"- {item.report_id} depends on {item.depends_on_report_id} (`{item.reason_code}`)"
            for item in plan.dependencies
        ]
        or ["- No report-to-report dependencies detected."]
    )
    lines.extend(["", "## Shared semantic model candidates", ""])
    lines.extend(
        [f"- {', '.join(group)}" for group in plan.shared_model_candidates]
        or ["- None detected from shared query names or table references."]
    )
    lines.extend(["", "## Testing requirements by validation level", ""])
    for level, description in _VALIDATION_REQUIREMENTS.items():
        lines.append(f"- **{level}:** {description}")
    lines.extend(["", "## Outstanding decisions", ""])
    lines.extend([f"- `{code}`" for code in plan.outstanding_decisions])
    lines.append("")
    return "\n".join(lines)


def _mark_plan(report_id: str, store: WorkItemStore) -> None:
    item = store.list_items().get(f"{report_id}:plan")
    if item is None or item.get("status") == WorkStatus.PENDING:
        store.claim(report_id, "plan")
        store.complete(report_id, "plan")
    elif item.get("status") == WorkStatus.FAILED:
        store.reset(report_id, "plan")
        store.claim(report_id, "plan")
        store.complete(report_id, "plan")
    elif item.get("status") == WorkStatus.IN_PROGRESS:
        store.complete(report_id, "plan")
    elif item.get("status") != WorkStatus.DONE:
        raise InvalidTransition("Planning work item has an unsupported status")


def run_plan(
    output_root: Path,
    database_strategy: str,
    default_target: str,
    stated_target: str | None = None,
) -> dict[str, Any]:
    try:
        inventory = InventoryDocument.model_validate_json(
            (output_root / "inventory" / "inventory.json").read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError("Discovery inventory is missing or invalid; run discover first") from exc
    assessment = _read_assessment(output_root / "assessment" / "assessment.json")
    plan = build_plan(assessment, inventory, database_strategy, default_target, stated_target)
    target = output_root / "migration-plan"
    target.mkdir(parents=True, exist_ok=True)
    (target / "plan.json").write_text(
        plan.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    names = report_names((item.report_id, item.source_report_name) for item in inventory.reports)
    (target / "plan.md").write_text(
        with_names(_plan_markdown(plan), names), encoding="utf-8", newline="\n"
    )
    state = WorkItemStore(output_root / "migration-reports" / ".migration-state.json")
    for report in plan.reports:
        _mark_plan(report.report_id, state)
    counts = {
        "reports_total": len(plan.reports),
        "waves": len(plan.waves),
        "quick_wins": len(plan.quick_wins),
        "high_risk": len(plan.high_risk_reports),
        "business_clarification": len(plan.business_clarification_reports),
        "consolidation_candidates": len(plan.consolidation_candidates),
        "manual_redevelopment": len(plan.manual_redevelopment_reports),
        "dependencies": len(plan.dependencies),
        "shared_model_candidates": len(plan.shared_model_candidates),
    }
    return {
        "command": "plan",
        "status": "ready",
        "counts": counts,
        "report_ids": [item.report_id for item in plan.reports],
        "report_names": {
            item.report_id: names.get(item.report_id, item.report_id) for item in plan.reports
        },
        "feature_codes": plan.outstanding_decisions,
        "waves": [
            {"wave": wave.wave, "report_ids": wave.report_ids, "status": "pending"}
            for wave in plan.waves
        ],
    }
