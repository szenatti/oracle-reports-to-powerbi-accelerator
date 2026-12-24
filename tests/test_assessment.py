from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from ora2pbi.assessment.config import AssessmentConfig, TargetOverride
from ora2pbi.assessment.engine import (
    AssessmentResult,
    _update_report_section,
    assess_inventory,
    run_assessment,
    score_report,
)
from ora2pbi.config import MigrationConfig, ReportTarget
from ora2pbi.discovery.models import (
    FeatureCount,
    FileInventory,
    InventoryDocument,
    InventoryReport,
    QueryReference,
    SourceLocation,
)
from ora2pbi.planning.engine import build_plan, run_plan
from ora2pbi.planning.readiness import plan_status
from ora2pbi.register import MigrationRegister, MigrationRegisterEntry

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "tests" / "golden"


def _report(
    report_id: str,
    name: str = "SYNTHETIC_REPORT",
    *,
    features: dict[str, int] | None = None,
    status: str = "discovered",
    queries: list[QueryReference] | None = None,
    duplicate_of: str | None = None,
    near_duplicate_of: list[str] | None = None,
    path: str | None = None,
) -> InventoryReport:
    source_path = path or f"oracle-reports/{report_id.lower()}.xml"
    return InventoryReport(
        report_id=report_id,
        source_report_name=name,
        source_relative_path=source_path,
        source_format="xml",
        source_file_hash="a" * 64,
        source_files=[source_path],
        status=status,  # type: ignore[arg-type]
        features=[
            FeatureCount(
                code=code,
                count=count,
                locations=(
                    [SourceLocation(element_path="/report/data/group[1]/group[2]")]
                    if code == "ORA_GROUP"
                    else []
                ),
            )
            for code, count in (features or {}).items()
        ],
        queries=queries or [],
        duplicate_of=duplicate_of,
        near_duplicate_of=near_duplicate_of or [],
    )


def _golden_reports() -> list[InventoryReport]:
    return [
        _report("RPT-0001", "SYNTHETIC_INVOICE", features={"ORA_FIELD": 1}),
        _report(
            "RPT-0002",
            features={"ORA_QUERY": 7},
            queries=[
                QueryReference(name=f"Q{index}", element_path=f"/report/Q{index}")
                for index in range(7)
            ],
        ),
        _report(
            "RPT-0003",
            features={
                "ORA_LEXICAL_PARAMETER": 6,
                "ORA_CHART": 1,
                "ORA_PAPER_LAYOUT": 1,
            },
        ),
        _report("RPT-0004", features={"ORA_LEXICAL_PARAMETER": 11}),
        _report("RPT-0005", features={"ORA_SRW_USER_EXIT": 1}),
        _report("RPT-0006", status="needs_extraction"),
        _report("RPT-0007", features={"ORA_CHART": 1}),
    ]


def _inventory(reports: list[InventoryReport]) -> InventoryDocument:
    return InventoryDocument(
        reports=reports,
        files=[
            FileInventory(
                relative_path=source,
                size_bytes=1,
                sha256="a" * 64,
                file_type="oracle-reports-xml",
                status="report_xml",
                report_id=report.report_id,
            )
            for report in reports
            for source in report.source_files
        ],
    )


def _summaries(results: dict[str, AssessmentResult]) -> list[dict[str, object]]:
    return [
        {
            "report_id": result.report_id,
            "score": result.score,
            "band": result.band,
            "recommended_target": result.recommended_target,
            "selected_target": result.selected_target,
            "reason_code": result.recommendation_code,
        }
        for result in results.values()
    ]


def test_synthetic_assessment_and_plan_match_golden_outputs() -> None:
    reports = _golden_reports()
    inventory = _inventory(reports)
    results = assess_inventory(
        inventory,
        AssessmentConfig(),
        default_target="interactive",
        database_strategy="oracle-retained",
    )
    plan = build_plan(list(results.values()), inventory, "oracle-retained", "interactive")
    expected_assessment = json.loads((GOLDEN / "assessment-summary.json").read_text())
    expected_plan = json.loads((GOLDEN / "plan-summary.json").read_text())

    assert _summaries(results) == expected_assessment
    assert {
        "waves": [{"wave": wave.wave, "report_ids": wave.report_ids} for wave in plan.waves],
        "quick_wins": plan.quick_wins,
        "high_risk_reports": plan.high_risk_reports,
        "business_clarification_reports": plan.business_clarification_reports,
        "manual_redevelopment_reports": plan.manual_redevelopment_reports,
        "execution_order": plan.execution_order,
    } == expected_plan


def test_rubric_is_complete_and_scores_unclassified_formulas_conservatively() -> None:
    report = _report("RPT-0001", features={"ORA_FORMULA_COLUMN": 1})

    score, factors, assumptions = score_report(report, AssessmentConfig())

    assert len(factors) == 23
    assert score == 3
    assert next(item for item in factors if item.factor == "complex_formula").points == 3
    assert "ASSUME_FORMULA_COMPLEX" in assumptions


def test_report_level_target_override_and_dashboard_request_are_independent() -> None:
    report = _report(
        "RPT-0001",
        "SYNTHETIC_INVOICE",
        features={"ORA_PAPER_LAYOUT": 1},
    )
    settings = [
        TargetOverride(
            report_id=report.report_id,
            target="interactive",
            dashboard_requested=True,
            reason="Synthetic business preference",
        )
    ]

    result = assess_inventory(
        InventoryDocument(reports=[report]),
        AssessmentConfig(),
        default_target="paginated",
        database_strategy="oracle-retained",
        target_overrides=settings,
    )[report.report_id]

    assert result.recommended_target == "paginated"
    assert result.selected_target == "interactive"
    assert result.selection_code == "TARGET_OVERRIDE"
    assert result.dashboard_requested is True
    assert result.override_reason == "Synthetic business preference"


def test_dashboard_only_request_preserves_its_reason_without_overriding_target() -> None:
    report = _report("RPT-0001", "SYNTHETIC_KPI_DASHBOARD")
    result = assess_inventory(
        InventoryDocument(reports=[report]),
        AssessmentConfig(),
        default_target="paginated",
        database_strategy="oracle-retained",
        target_overrides=[
            TargetOverride(
                report_id=report.report_id,
                dashboard_requested=True,
                reason="Synthetic service dashboard request",
            )
        ],
    )[report.report_id]

    assert result.recommended_target == "interactive"
    assert result.selected_target == "interactive"
    assert result.selection_code == "TARGET_ANALYTIC_NAME"
    assert result.dashboard_requested is True
    assert result.override_reason == "Synthetic service dashboard request"


def test_target_rules_cover_analytic_names_column_bands_and_unknown_overrides() -> None:
    executive = _report("RPT-0001", "SYNTHETIC_KPI_DASHBOARD")
    many_columns = _report(
        "RPT-0002",
        features={"ORA_DATA_ITEM": 8},
    )
    results = assess_inventory(
        InventoryDocument(reports=[executive, many_columns]),
        AssessmentConfig(),
        default_target="paginated",
        database_strategy="oracle-retained",
    )
    assert results["RPT-0001"].recommended_target == "interactive"
    assert results["RPT-0001"].recommendation_code == "TARGET_ANALYTIC_NAME"
    assert results["RPT-0002"].recommended_target == "paginated"
    assert results["RPT-0002"].recommendation_code == "TARGET_MANY_COLUMNS"

    with pytest.raises(ValueError, match="missing from the inventory"):
        assess_inventory(
            InventoryDocument(reports=[executive]),
            AssessmentConfig(),
            default_target="paginated",
            database_strategy="oracle-retained",
            target_overrides=[
                TargetOverride(
                    report_id="RPT-0003",
                    target="interactive",
                    reason="Synthetic override",
                )
            ],
        )


def test_database_dependencies_and_non_retained_handoff_are_reported() -> None:
    report = _report(
        "RPT-0001",
        queries=[
            QueryReference(
                name="Q_SYNTHETIC",
                element_path="/report/Q_SYNTHETIC",
                table_references=["SYNTHETIC.RESOLVED", "SYNTHETIC.MISSING"],
                unresolved_tables=["SYNTHETIC.MISSING"],
            )
        ],
    )

    result = assess_inventory(
        InventoryDocument(reports=[report]),
        AssessmentConfig(),
        default_target="paginated",
        database_strategy="azure-sql-db",
    )[report.report_id]

    assert result.database_dependencies == {
        "queries": 1,
        "resolved_catalogue_objects": 1,
        "unresolved_catalogue_objects": 1,
        "queries_requiring_handoff": 1,
    }


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("SYNTHETIC_KPI_CSV", ("paginated", "TARGET_EXTRACT_NAME")),
        ("synthetic-dashboard-extract", ("paginated", "TARGET_EXTRACT_NAME")),
        ("SYNTHETIC_KPI", ("interactive", "TARGET_ANALYTIC_NAME")),
        ("SYNTHETIC_EXTRACTION_KPI", ("interactive", "TARGET_ANALYTIC_NAME")),
    ],
)
def test_reports_named_as_extracts_are_not_made_interactive(
    name: str, expected: tuple[str, str]
) -> None:
    report = _report("RPT-0001", name, features={"ORA_SUMMARY_COLUMN": 1})

    result = assess_inventory(
        InventoryDocument(reports=[report]),
        AssessmentConfig(),
        default_target="paginated",
        database_strategy="oracle-retained",
    )[report.report_id]

    assert (result.recommended_target, result.recommendation_code) == expected


def test_bind_column_reference_is_assisted_like_a_data_link() -> None:
    report = _report("RPT-0001", features={"ORA_BIND_PARAMETER": 2, "ORA_BIND_COLUMN_REFERENCE": 1})

    result = assess_inventory(
        InventoryDocument(reports=[report]),
        AssessmentConfig(),
        default_target="paginated",
        database_strategy="oracle-retained",
    )[report.report_id]

    assert result.automation == {"auto": 2, "assisted": 1, "manual": 0, "unsupported": 0}
    assert "ASSUME_UNKNOWN_COMPONENT_ASSISTED" not in result.automation_assumption_codes


def test_assess_updates_register_consolidated_report_and_work_state(tmp_path: Path) -> None:
    report = _report("RPT-0001", "SYNTHETIC_INVOICE", features={"ORA_FIELD": 1})
    inventory = InventoryDocument(reports=[report])
    output = tmp_path / "output"
    (output / "inventory").mkdir(parents=True)
    (output / "migration-reports").mkdir()
    (output / "inventory" / "inventory.json").write_text(
        inventory.model_dump_json(), encoding="utf-8"
    )
    (output / "migration-reports" / "register.json").write_text(
        MigrationRegister(
            reports=[
                MigrationRegisterEntry(
                    report_id=report.report_id,
                    source_report_name=report.source_report_name,
                    source_format=report.source_format,
                    source_file_hash=report.source_file_hash,
                )
            ]
        ).model_dump_json(),
        encoding="utf-8",
    )
    (output / "migration-reports" / f"migration-{report.report_id}.md").write_text(
        "<!-- PHASE:DISCOVERY -->\n## 1. Discovery\n\nSynthetic.\n"
        "<!-- PHASE:ASSESSMENT -->\n## 2. Assessment\n\nNot started.\n"
        "<!-- PHASE:CONVERSION -->\n## 3. Conversion\n\nNot started.\n"
        "<!-- PHASE:ACTIONS -->\n## Consolidated Action Items\n\nPending.\n",
        encoding="utf-8",
    )

    result = run_assessment(
        output,
        AssessmentConfig(),
        default_target="interactive",
        database_strategy="oracle-retained",
    )

    register = MigrationRegister.model_validate_json(
        (output / "migration-reports" / "register.json").read_text(encoding="utf-8")
    )
    entry = register.reports[0]
    reports_root = output / "migration-reports"
    consolidated = (reports_root / f"migration-{report.source_report_name}.md").read_text(
        encoding="utf-8"
    )
    work = json.loads(
        (output / "migration-reports" / ".migration-state.json").read_text(encoding="utf-8")
    )
    assert result["reports"][0]["band"] == "low"
    assert entry.complexity == "low"
    assert entry.complexity_score == 0
    assert entry.selected_target == "paginated"
    assert entry.assessment_status == "ready"
    assert "### 2.1 Executive summary" in consolidated
    assert "### 2.3 Scoring breakdown" in consolidated
    assert "<!-- PHASE:CONVERSION -->" in consolidated
    assert "<!-- PHASE:ACTIONS -->\n## Consolidated Action Items\n\nPending." in consolidated
    assert work["items"]["RPT-0001:assess"]["status"] == "done"
    assert not (reports_root / f"migration-{report.report_id}.md").exists()
    assert "RPT-0001" not in consolidated
    assert "RPT-0001" not in (output / "assessment" / "assessment.md").read_text(encoding="utf-8")


def test_consolidated_assessment_report_uses_findings_and_action_item_conventions(
    tmp_path: Path,
) -> None:
    report = _report("RPT-0001", features={"ORA_SRW_USER_EXIT": 1})
    report.features[0].locations = [
        SourceLocation(element_path="/report/programUnits/function[1]", line=12)
    ]
    result = assess_inventory(
        InventoryDocument(reports=[report]),
        AssessmentConfig(),
        default_target="paginated",
        database_strategy="oracle-retained",
    )[report.report_id]
    reports_root = tmp_path / "migration-reports"
    reports_root.mkdir()
    path = reports_root / f"migration-{report.report_id}.md"
    path.write_text(
        "<!-- PHASE:ASSESSMENT -->\nNot started.\n"
        "<!-- PHASE:CONVERSION -->\nNot started.\n"
        "<!-- PHASE:ACTIONS -->\nPending.\n",
        encoding="utf-8",
    )

    _update_report_section(result, report, reports_root)
    rendered = path.read_text(encoding="utf-8")

    assert "#### Finding A-001: ORA_SRW_USER_EXIT" in rendered
    assert "| **Severity** | CRITICAL |" in rendered
    assert "| **Category** | Migration blocker |" in rendered
    assert "| **Location** | `/report/programUnits/function[1], line 12` |" in rendered
    assert "| # | Priority | Finding | Action | Status |" in rendered
    assert "| 1 | Must Fix | A-001 |" in rendered
    assert "<!-- PHASE:CONVERSION -->\nNot started." in rendered
    assert "<!-- PHASE:ACTIONS -->\nPending." in rendered


def test_assessment_config_requires_all_weights_and_unique_report_overrides() -> None:
    with pytest.raises(ValueError, match="every rubric factor"):
        AssessmentConfig(weights={"extra_query": 1})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unique report IDs"):
        MigrationConfig(
            targets={
                "default": ReportTarget.PAGINATED,
                "overrides": [
                    TargetOverride(report_id="RPT-0001", target="both", reason="Synthetic"),
                    TargetOverride(report_id="RPT-0001", target="interactive", reason="Synthetic"),
                ],
            }
        )


def test_plan_is_invalidated_by_covered_source_change(tmp_path: Path) -> None:
    output = tmp_path / "output"
    input_root = tmp_path / "input"
    source = input_root / "oracle-reports" / "synthetic.xml"
    source.parent.mkdir(parents=True)
    source.write_text("<report>synthetic</report>", encoding="utf-8")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    report = _report(
        "RPT-0001",
        features={"ORA_FIELD": 1},
        path="oracle-reports/synthetic.xml",
    ).model_copy(update={"source_file_hash": digest})
    inventory = InventoryDocument(
        reports=[report],
        files=[
            FileInventory(
                relative_path=report.source_relative_path,
                size_bytes=source.stat().st_size,
                sha256=digest,
                file_type="oracle-reports-xml",
                status="report_xml",
                report_id=report.report_id,
            )
        ],
    )
    result = assess_inventory(
        inventory,
        AssessmentConfig(),
        default_target="paginated",
        database_strategy="oracle-retained",
    )
    output.mkdir()
    (output / "inventory").mkdir()
    (output / "assessment").mkdir()
    (output / "inventory" / "inventory.json").write_text(
        inventory.model_dump_json(), encoding="utf-8"
    )
    (output / "assessment" / "assessment.json").write_text(
        json.dumps({"reports": [item.model_dump(mode="json") for item in result.values()]}),
        encoding="utf-8",
    )
    run_plan(output, "oracle-retained", "paginated")

    assert plan_status(output, input_root)["plan_valid"] is True

    source.write_text("<report>changed synthetic</report>", encoding="utf-8")
    changed = plan_status(output, input_root)
    assert changed["plan_valid"] is False
    assert changed["reason_codes"] == ["PLAN_SOURCE_CHANGED"]
