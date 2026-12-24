from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from lxml import etree
from typer.testing import CliRunner

from ora2pbi.conversion.models import ConversionTrace, ProjectTrace
from ora2pbi.crd.models import CommonReportDefinition
from ora2pbi.crd.xml_to_crd import convert_xml_to_crd, load_crd
from ora2pbi.discovery.catalog import build_catalogue
from ora2pbi.discovery.config import DiscoveryConfig
from ora2pbi.generators.dax import render_dax
from ora2pbi.generators.expressions import (
    ExpressionError,
    convert_format_mask,
    render_expression,
)
from ora2pbi.generators.pbip import generate_pbip
from ora2pbi.generators.rdl import (
    RDL_NAMESPACE,
    GenerationOptions,
    component_trace_ids,
    generate_rdl,
)
from ora2pbi.register import MigrationRegister
from ora2pbi.validation.pbip_checks import JsonSchemaStore, check_pbip, resolve_schema_folder
from ora2pbi.validation.rdl_checks import check_rdl

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
FIXTURE_CRD = ROOT / "tests" / "fixtures" / "phase4-complete.crd.json"
_NS = {"r": RDL_NAMESPACE}
_AMOUNT = {"node": "column", "ref": "C_AMOUNT"}


def _number(value: object) -> dict[str, object]:
    return {"node": "literal", "valueType": "number", "value": value}


def _example_crd(name: str, report_id: str = "RPT-0001") -> CommonReportDefinition:
    source = EXAMPLES / "oracle-reports" / f"{name}.xml"
    return convert_xml_to_crd(
        source,
        report_id,
        f"oracle-reports/{source.name}",
        "xml",
        hashlib.sha256(source.read_bytes()).hexdigest(),
        DiscoveryConfig(),
        build_catalogue(EXAMPLES / "database-schema"),
    )


@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (
            {
                "node": "binary",
                "operator": "add",
                "left": {
                    "node": "binary",
                    "operator": "multiply",
                    "left": _AMOUNT,
                    "right": _number(".5"),
                },
                "right": _number(1),
            },
            "=(Fields!AMOUNT.Value * 0.5) + 1",
        ),
        (
            {"node": "function", "name": "nvl", "arguments": [_AMOUNT, _number(0)]},
            "=IIf(IsNothing(Fields!AMOUNT.Value), 0, Fields!AMOUNT.Value)",
        ),
        (
            {
                "node": "case",
                "branches": [
                    {
                        "when": {
                            "node": "binary",
                            "operator": "eq",
                            "left": {"node": "parameter", "ref": "P_STATUS"},
                            "right": {"node": "literal", "valueType": "string", "value": 'a "b"'},
                        },
                        "then": _number(1),
                    }
                ],
                "else": _number(0),
            },
            "=Switch(Not IsNothing(Parameters!P_STATUS.Value) AndAlso "
            'Parameters!P_STATUS.Value = "a ""b""", 1, True, 0)',
        ),
        (
            {
                "node": "unary",
                "operator": "not",
                "operand": {
                    "node": "binary",
                    "operator": "gt",
                    "left": _AMOUNT,
                    "right": _number(1),
                },
            },
            "=Not IsNothing(Fields!AMOUNT.Value) AndAlso Fields!AMOUNT.Value <= 1",
        ),
        (
            {
                "node": "binary",
                "operator": "notDistinct",
                "left": _AMOUNT,
                "right": {"node": "literal", "valueType": "null", "value": None},
            },
            "=IsNothing(Fields!AMOUNT.Value)",
        ),
        (
            {
                "node": "format",
                "mask": "DD-MON-YYYY",
                "value": {"node": "systemValue", "name": "sysdate"},
            },
            '=Format(Globals!ExecutionTime, "dd-MMM-yyyy")',
        ),
    ],
)
def test_crd_expressions_render_as_visual_basic(node: dict[str, Any], expected: str) -> None:
    assert render_expression(node, {"C_AMOUNT": "AMOUNT"}, {"P_STATUS": "P_STATUS"}) == expected


@pytest.mark.parametrize(
    ("node", "reason"),
    [
        ({"node": "column", "ref": "C_OTHER_QUERY"}, "FORMULA_REFERENCE_NOT_IN_DATASET"),
        ({"node": "function", "name": "substr", "arguments": [_AMOUNT, _number(1)]}, None),
        ({"node": "format", "mask": "Q", "value": _AMOUNT}, "FORMAT_MASK_NOT_CONVERTED"),
        (
            {
                "node": "case",
                "branches": [
                    {
                        "when": {
                            "node": "binary",
                            "operator": "eq",
                            "left": _AMOUNT,
                            "right": _number(0),
                        },
                        "then": _number(0),
                    }
                ],
                "else": {
                    "node": "binary",
                    "operator": "divide",
                    "left": _number(1),
                    "right": _AMOUNT,
                },
            },
            "FORMULA_CONDITIONAL_DIVISION",
        ),
    ],
)
def test_expressions_outside_the_subset_raise_a_reason_code(
    node: dict[str, Any], reason: str | None
) -> None:
    with pytest.raises(ExpressionError) as error:
        render_expression(node, {"C_AMOUNT": "AMOUNT"}, {})
    assert error.value.reason_code == (reason or "FORMULA_FUNCTION_UNSUPPORTED")


@pytest.mark.parametrize(
    ("mask", "expected"),
    [
        ("999", ("##0", False)),
        ("FM999G999D00", ("###,###.00", False)),
        ("0999", ("0000", False)),
        ("99G99", ("##,#0", True)),
        ("L999D99", ("C2", True)),
        ("FM999.99", ("###.##", True)),
        ("DD/MM/YYYY", ("dd\\/MM\\/yyyy", False)),
        ("FMDD", ("%d", False)),
        ("FMDD Month YYYY", ("d MMMM yyyy", False)),
        ("DD-MON-RR", ("dd-MMM-yy", True)),
        ('HH24:MI "h"', ("HH\\:mm 'h'", False)),
        ("Q", None),
        ("NNNGNN0", ("###,##0", False)),
    ],
)
def test_common_oracle_format_masks_convert_or_are_refused(
    mask: str, expected: tuple[str, bool] | None
) -> None:
    converted = convert_format_mask(mask)
    result = None if converted is None else (converted.net_format, converted.approximate)
    assert result == expected


def test_generated_rdl_matches_the_checked_in_examples_and_is_deterministic() -> None:
    spec = importlib.util.spec_from_file_location(
        "generate_example_reports", ROOT / "scripts" / "generate_example_reports.py"
    )
    assert spec is not None and spec.loader is not None
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)

    first = generator.example_reports()
    second = generator.example_reports()

    assert first == second
    for relative_path, content in first.items():
        assert (EXAMPLES / relative_path).read_bytes() == content, (
            "Regenerate with python scripts/generate_example_reports.py"
        )


@pytest.mark.parametrize(
    "source", sorted((EXAMPLES / "oracle-reports").glob("*.xml")), ids=lambda path: path.stem
)
def test_every_example_passes_static_checks_with_a_complete_trace(source: Path) -> None:
    crd = _example_crd(source.stem)

    result = generate_rdl(crd)
    checks = check_rdl(result.rdl, crd, result.trace)

    assert checks.levels["L0"] == "pass", checks.checks
    assert checks.levels["L1"] in {"pass", "pass_with_warnings"}, checks.checks
    assert component_trace_ids(crd) <= {entry.trace_id for entry in result.trace}

    # Microsoft's project schemas are checked when scripts/setup/fetch_pbir_schemas.py has run.
    folder = resolve_schema_folder(ROOT)
    project = generate_pbip(crd, source.stem)
    project_checks = check_pbip(
        project.files,
        source.stem,
        crd,
        project.trace,
        JsonSchemaStore(folder) if folder is not None else None,
    )
    assert project_checks.levels["L0"] == "pass", project_checks.checks
    assert project_checks.levels["L0_SCHEMA"] in {"pass", "not_run"}, project_checks.checks
    assert project_checks.levels["L1"] in {"pass", "pass_with_warnings"}, project_checks.checks


def test_phase4_rdl_keeps_sql_binds_groups_and_visible_placeholders() -> None:
    result = generate_rdl(load_crd(FIXTURE_CRD))
    root = etree.fromstring(result.rdl)
    codes = {finding.code for finding in result.findings}

    query = root.find(".//r:DataSet[@Name='Q_ORDERS']/r:Query", _NS)
    assert query is not None
    assert "&P_ORDER_FILTER" in query.findtext("r:CommandText", namespaces=_NS)
    parameter = query.find("r:QueryParameters/r:QueryParameter", _NS)
    assert parameter is not None and parameter.get("Name") == ":P_STATUS"
    assert parameter.findtext("r:Value", namespaces=_NS) == "=Parameters!P_STATUS.Value"
    assert root.findtext(".//r:ConnectString", namespaces=_NS) == (
        'Data Source="SET_ORACLE_NET_SERVICE_NAME"'
    )
    expressions = [element.text for element in root.iter(f"{{{RDL_NAMESPACE}}}GroupExpression")]
    assert expressions == ["=Fields!CUSTOMER_ID.Value", "=Fields!CUSTOMER_ID1.Value"]
    values = [element.text for element in root.iter(f"{{{RDL_NAMESPACE}}}Value")]
    assert "=(Fields!AMOUNT.Value * 2) + 1" in values
    assert "[Manual: CS_ORDER_TOTAL]" in values
    assert "=Globals!PageNumber" in values
    assert {
        "LEXICAL_PARAMETER_NOT_CONVERTED",
        "SUMMARY_ABOVE_RESET_GROUP",
        "DATA_LINK_NOT_CONVERTED",
        "SYSTEM_PARAMETER_NOT_CONVERTED",
    } <= codes
    statuses = {entry.trace_id.rsplit("/", 1)[-1]: entry.status for entry in result.trace}
    assert statuses["CF_ARITHMETIC"] == "auto"
    assert statuses["CP_REVIEW"] == "manual"
    assert statuses["CS_UNKNOWN"] == "unsupported"


_FORMULA_REPORT = """<report name="SYNTHETIC_FORMULAS">
  <data>
    <dataSource name="Q_EMP">
      <select><![CDATA[SELECT deptno, sal, qty FROM synthetic.synthetic_emp]]></select>
      <group name="G_DEPT">
        <dataItem name="DEPTNO" datatype="number"/>
        <summary name="CS_DEPT" source="SAL" function="sum" reset="G_DEPT" compute="group"/>
      </group>
      <group name="G_EMP">
        <dataItem name="SAL" datatype="number"/>
        <dataItem name="QTY" datatype="number"/>
        <formula name="CF_A" source="CF_A" datatype="number"/>
        <formula name="CF_B" source="CF_B" datatype="number"/>
        <formula name="CF_RATIO" source="CF_RATIO" datatype="number"/>
        <formula name="CF_LABEL" source="CF_LABEL" datatype="character"/>
      </group>
    </dataSource>
  </data>
  <programUnits>
    <function name="CF_A"><textSource><![CDATA[
      function CF_A return number is begin return NVL(:CF_B, 0); end;]]></textSource></function>
    <function name="CF_B"><textSource><![CDATA[
      function CF_B return number is begin
        return :SAL / :CS_DEPT * 100; end;]]></textSource></function>
    <function name="CF_RATIO"><textSource><![CDATA[
      function CF_RATIO return number is begin
        return DECODE(:QTY, 0, 0, :SAL / :QTY); end;]]></textSource></function>
    <function name="CF_LABEL"><textSource><![CDATA[
      function CF_LABEL return char is begin
        return DECODE(:QTY, NULL, 'none', 'some'); end;]]></textSource></function>
  </programUnits>
</report>
"""


def test_formulas_that_report_expressions_would_change_become_placeholders(
    tmp_path: Path,
) -> None:
    source = tmp_path / "synthetic-formulas.xml"
    source.write_text(_FORMULA_REPORT, encoding="utf-8")
    crd = convert_xml_to_crd(
        source,
        "RPT-0001",
        "oracle-reports/synthetic-formulas.xml",
        "xml",
        hashlib.sha256(source.read_bytes()).hexdigest(),
        DiscoveryConfig(),
        build_catalogue(EXAMPLES / "database-schema"),
    )

    result = generate_rdl(crd)

    entries = {entry.trace_id.rsplit("/", 1)[-1]: entry for entry in result.trace}
    fields = {
        element.get("Name"): element.findtext("r:Value", namespaces=_NS)
        for element in etree.fromstring(result.rdl).iter(f"{{{RDL_NAMESPACE}}}Field")
    }
    assert check_rdl(result.rdl, crd, result.trace).levels["L0"] == "pass"
    assert entries["CF_B"].finding_codes == ["FORMULA_REFERENCES_SUMMARY"]
    assert entries["CF_A"].finding_codes == ["FORMULA_USES_UNCONVERTED_FORMULA"]
    assert entries["CF_RATIO"].finding_codes == ["FORMULA_CONDITIONAL_DIVISION"]
    assert {entries[name].status for name in ("CF_A", "CF_B", "CF_RATIO")} == {"manual"}
    assert entries["CF_LABEL"].status == "auto"
    assert fields["CF_LABEL"] == '=Switch(IsNothing(Fields!QTY.Value), "none", True, "some")'
    assert not {"CF_A", "CF_B", "CF_RATIO"} & set(fields)


def test_summaries_use_the_scope_of_their_reset_group_without_a_layout() -> None:
    result = generate_rdl(_example_crd("grouped-summary"))
    values = [
        element.text for element in etree.fromstring(result.rdl).iter(f"{{{RDL_NAMESPACE}}}Value")
    ]

    assert '=Sum(Fields!AMOUNT.Value, "G_ORDER")' in values
    assert '=Sum(Fields!AMOUNT.Value, "Q_ORDERS")' in values
    assert all(entry.status == "auto" for entry in result.trace)


_PHASE4_RDL = generate_rdl(load_crd(FIXTURE_CRD)).rdl.decode("utf-8")


def _replace(old: str, new: str) -> Callable[[str], str]:
    def mutate(text: str) -> str:
        assert old in text
        return text.replace(old, new, 1)

    return mutate


def _drop_first_column(text: str) -> str:
    root = etree.fromstring(text.encode("utf-8"))
    column = root.find(".//r:TablixColumn", _NS)
    assert column is not None
    column.getparent().remove(column)
    return etree.tostring(root, encoding="unicode")


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (
            _replace("=Fields!ORDER_ID.Value</Value>", "=Fields!MISSING.Value</Value>"),
            "RDL_UNKNOWN_FIELD",
        ),
        (
            _replace(
                "=Fields!ORDER_ID.Value</Value>",
                '=Sum(Fields!ORDER_ID.Value, "NoSuchGroup")</Value>',
            ),
            "RDL_AGGREGATE_SCOPE_INVALID",
        ),
        (
            _replace("=Globals!PageNumber", "=Fields!ORDER_ID.Value"),
            "RDL_FIELD_OUTSIDE_DATA_REGION",
        ),
        (
            _replace("=Parameters!P_STATUS.Value", "=Parameters!P_NOPE.Value"),
            "RDL_UNKNOWN_PARAMETER",
        ),
        (_drop_first_column, "RDL_TABLIX_COLUMN_MISMATCH"),
        (
            _replace(
                "<DataProvider>ORACLE</DataProvider>",
                "<DataProvider>ORACLE</DataProvider></ConnectionProperties>"
                "<DataSourceReference>Shared</DataSourceReference><ConnectionProperties>",
            ),
            "PBI_SHARED_DATA_SOURCE",
        ),
        (
            _replace("<FontFamily>Arial</FontFamily>", "<FontFamily>Futura</FontFamily>"),
            "PBI_FONT_NOT_SUPPORTED",
        ),
        (_replace("</Report>", ""), "RDL_NOT_WELL_FORMED"),
    ],
)
def test_static_checks_report_broken_references_and_service_rules(
    mutate: Callable[[str], str], code: str
) -> None:
    checks = check_rdl(mutate(_PHASE4_RDL).encode("utf-8"))

    assert code in {check.code for check in checks.checks}
    expected = "pass_with_warnings" if code == "PBI_FONT_NOT_SUPPORTED" else "fail"
    assert expected in checks.levels.values()


Runner = Callable[..., dict[str, Any]]


def _pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Runner, Path, Path]:
    import ora2pbi.cli as cli

    repository = tmp_path / "repository"
    (repository / "config").mkdir(parents=True)
    for example in (ROOT / "config").glob("*.example.yaml"):
        shutil.copyfile(example, repository / "config" / example.name)
    shutil.copytree(EXAMPLES, repository / "examples")
    workspace = tmp_path / "workspace"
    monkeypatch.setattr(cli, "_repository_root", lambda: repository)
    monkeypatch.setattr(cli, "verify_repository", lambda _root: SimpleNamespace(passed=True))
    runner = CliRunner()

    def run(*arguments: str, code: int = 0, workspace_option: bool = True) -> dict[str, Any]:
        extra = ["--workspace", str(workspace)] if workspace_option else []
        result = runner.invoke(cli.app, [*arguments, *extra, "--format", "agent"])
        assert result.exit_code == code, result.output
        return json.loads(result.stdout) if result.stdout.strip() else {}

    return run, repository, workspace


def _hashes(folder: Path) -> dict[str, str]:
    return {
        path.relative_to(folder).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def test_convert_runs_the_plan_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run, _, workspace = _pipeline(tmp_path, monkeypatch)
    copied = run("init", "--examples")["examples_copied"]
    run("configure", "--defaults", workspace_option=False)
    for command in ("discover", "assess"):
        run(command)
    blocked = run("convert", code=3)
    run("plan")

    summary = run("convert")

    output = workspace / "output"
    paginated = output / "paginated-reports"
    examples = [path for path in (EXAMPLES / "oracle-reports").iterdir() if path.suffix == ".xml"]
    assert copied == len(examples) + len(list((EXAMPLES / "database-schema").glob("[!.]*")))
    assert blocked["reason_codes"] == ["PLAN_MISSING"]
    assert summary["status"] == "ready"
    counts = summary["counts"]
    assert counts["reports_converted"] + counts["reports_skipped"] == len(examples)
    assert counts["reports_failed"] == 0 and counts["check_errors"] == 0
    stdout = json.dumps(summary)
    for name in ("Q_ORDERS", "P_STATUS", "CUSTOMER_ID", "synthetic", "SELECT"):
        assert name not in stdout
    register = MigrationRegister.model_validate_json(
        (output / "migration-reports" / "register.json").read_text(encoding="utf-8")
    )
    work = json.loads(
        (output / "migration-reports" / ".migration-state.json").read_text(encoding="utf-8")
    )
    views = {item["report_id"]: item for item in summary["reports"]}
    interactive = [report_id for report_id, view in views.items() if "interactive" in view]
    assert interactive, "the synthetic examples include an interactive report"
    assert counts["projects_converted"] == len(interactive) and counts["projects_failed"] == 0
    for report_id in summary["report_ids"]:
        entry = next(item for item in register.reports if item.report_id == report_id)
        stem = Path(entry.source_relative_path or "").stem
        consolidated = (output / "migration-reports" / f"migration-{stem}.md").read_text(
            encoding="utf-8"
        )
        locations = []
        if "counts" in views[report_id]:
            trace = ConversionTrace.model_validate_json(
                (paginated / f"{stem}.trace.json").read_text(encoding="utf-8")
            )
            rdl = (paginated / f"{stem}.rdl").read_bytes()
            assert trace.rdl_sha256 == hashlib.sha256(rdl).hexdigest()
            assert trace.report_name == stem
            assert entry.validation_levels["L0_XSD"] == "not_run"
            assert "### 3.1 Summary" in consolidated
            locations.append(f"paginated-reports/{stem}.rdl")
        if report_id in interactive:
            project = ProjectTrace.model_validate_json(
                (output / "powerbi-projects" / f"{stem}.trace.json").read_text(encoding="utf-8")
            )
            assert project.project_file == f"powerbi-projects/{stem}/{stem}.pbip"
            assert (output / project.project_file).is_file()
            assert project.static_checks["L0"] != "fail" and project.static_checks["L1"] != "fail"
            assert "Interactive report (Power BI project)" in consolidated
            locations.append(project.project_file)
        assert entry.conversion_status == "done"
        assert entry.generated_report_location == "; ".join(locations)
        assert entry.validation_status == "not_run"
        assert work["items"][f"{report_id}:convert"]["status"] == "done"
        assert report_id not in consolidated
        assert "<!-- PHASE:VALIDATION -->" in consolidated

    readme = (output / "README.md").read_text(encoding="utf-8")
    manual = next(line for line in readme.splitlines() if "manual work to do:**" in line)
    assert "phase4-complete" in manual and "simple-tabular" not in manual
    assert summary["summary_file"] == "README.md"
    assert "RPT-" not in readme
    for target in re.findall(r"\]\(<([^>]+)>\)", readme):
        assert (output / target).is_file(), target
    for document in ("inventory/inventory.md", "migration-plan/plan.md"):
        assert f"(<{document}>)" in readme
    for report_id in summary["report_ids"]:
        entry = next(item for item in register.reports if item.report_id == report_id)
        stem = Path(entry.source_relative_path or "").stem
        assert f"(<migration-reports/migration-{stem}.md>)" in readme
        if "counts" in views[report_id]:
            assert f"(<paginated-reports/{stem}.rdl>)" in readme
        if report_id in interactive:
            assert f"(<powerbi-projects/{stem}/{stem}.pbip>)" in readme

    first = _hashes(paginated)
    first_projects = _hashes(output / "powerbi-projects")
    assert run("convert") == summary
    assert _hashes(paginated) == first
    assert _hashes(output / "powerbi-projects") == first_projects

    first_entry = next(
        item
        for item in register.reports
        if item.report_id in summary["report_ids"] and "counts" in views[item.report_id]
    )
    edited = paginated / f"{Path(first_entry.source_relative_path or '').stem}.rdl"
    edited.write_bytes(edited.read_bytes() + b"<!-- reviewer edit -->\n")
    protected = run("convert")
    proposed = edited.with_name(f"{edited.stem}.proposed.rdl")
    assert protected["counts"]["files_protected"] == 1
    assert edited.read_bytes().endswith(b"<!-- reviewer edit -->\n")
    assert hashlib.sha256(proposed.read_bytes()).hexdigest() == first[edited.name]

    accepted = run("convert", "--accept-overwrite")
    assert accepted["counts"]["files_protected"] == 0
    assert not proposed.exists()
    assert _hashes(paginated) == first

    project_entry = next(item for item in register.reports if item.report_id == interactive[0])
    stem = Path(project_entry.source_relative_path or "").stem
    folder = output / "powerbi-projects" / stem
    (folder / ".pbi").mkdir()
    (folder / ".pbi" / "localSettings.json").write_text("{}", encoding="utf-8")
    assert run("convert")["counts"]["files_protected"] == 0, "Desktop's local files are not edits"
    model = folder / f"{stem}.SemanticModel" / "definition" / "model.tmdl"
    model.write_text(model.read_text(encoding="utf-8") + "// reviewer edit\n", encoding="utf-8")
    protected = run("convert")
    assert protected["counts"]["files_protected"] == 1
    assert model.read_text(encoding="utf-8").endswith("// reviewer edit\n")
    assert (output / "powerbi-projects" / f"{stem}.proposed" / f"{stem}.pbip").is_file()
    run("convert", "--accept-overwrite")
    assert not (output / "powerbi-projects" / f"{stem}.proposed").exists()
    assert {
        key: value
        for key, value in _hashes(output / "powerbi-projects").items()
        if "/.pbi/" not in key
    } == first_projects


def test_convert_refuses_scope_and_strategy_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _, _ = _pipeline(tmp_path, monkeypatch)
    run("init", "--examples")
    run(
        "configure",
        "--database-strategy",
        "oracle-retained",
        "--target",
        "paginated",
        workspace_option=False,
    )
    for command in ("discover", "assess", "plan"):
        run(command)

    run("convert", "--reports", "RPT-9999", code=2)
    run("configure", "--database-strategy", "azure-sql-db", workspace_option=False)
    changed = run("convert", code=2)
    run("plan")
    handoff = run("convert", code=2)

    assert changed["reason_codes"] == ["PLAN_STRATEGY_CHANGED"]
    assert handoff["reason_codes"] == ["DATABASE_HANDOFF_REQUIRED"]


def test_one_failing_report_does_not_stop_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ora2pbi.conversion.engine as engine

    run, _, workspace = _pipeline(tmp_path, monkeypatch)
    run("init", "--examples")
    run(
        "configure",
        "--database-strategy",
        "oracle-retained",
        "--target",
        "paginated",
        workspace_option=False,
    )
    for command in ("discover", "assess", "plan"):
        run(command)
    original = engine.generate_rdl

    def fail_for_one(crd: CommonReportDefinition, options: Any = None) -> Any:
        if crd.report.id == "RPT-0001":
            raise KeyError("Q_PAYROLL_SECRET")
        return original(crd, options)

    monkeypatch.setattr(engine, "generate_rdl", fail_for_one)

    summary = run("convert", code=1)

    failed = next(item for item in summary["reports"] if item["report_id"] == "RPT-0001")
    register = MigrationRegister.model_validate_json(
        (workspace / "output" / "migration-reports" / "register.json").read_text(encoding="utf-8")
    )
    entry = next(item for item in register.reports if item.report_id == "RPT-0001")
    assert failed["status"] == "failed" and failed["reason_codes"] == ["GENERATION_FAILED"]
    assert summary["counts"]["reports_converted"] >= 1
    assert "Q_PAYROLL_SECRET" not in json.dumps(summary)
    assert entry.conversion_status == "failed" and entry.error_details == "GENERATION_FAILED"
    stem = Path(entry.source_relative_path or "").stem
    assert not (workspace / "output" / "paginated-reports" / f"{stem}.rdl").exists()


def test_a_locked_output_file_fails_one_report_and_keeps_the_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ora2pbi.conversion.engine as engine

    run, _, workspace = _pipeline(tmp_path, monkeypatch)
    run("init", "--examples")
    run("configure", "--defaults", "--target", "both", workspace_option=False)
    for command in ("discover", "assess", "plan"):
        run(command)
    original = engine._replace_file

    def locked(path: Path, data: bytes) -> None:
        if path.name == "simple-tabular.rdl":
            raise PermissionError("locked")
        original(path, data)

    monkeypatch.setattr(engine, "_replace_file", locked)
    summary = run("convert", code=1)
    monkeypatch.setattr(engine, "_replace_file", original)
    repeated = run("convert")

    failed = [item for item in summary["reports"] if item["status"] == "failed"]
    assert [item["reason_codes"] for item in failed] == [["OUTPUT_WRITE_FAILED"]]
    assert summary["counts"]["reports_converted"] == len(summary["reports"]) - 1
    # The files the first run did write are recognised as its own, not as edits.
    assert repeated["counts"]["files_protected"] == 0
    assert repeated["counts"]["reports_failed"] == 0

    settings = workspace / "output/powerbi-projects/simple-tabular/simple-tabular.Report/.pbi"
    settings.mkdir()
    (settings / "unappliedChanges.json").write_text("{}", encoding="utf-8")
    run("convert")
    assert (settings / "unappliedChanges.json").is_file()
    assert not list((workspace / "output/powerbi-projects").glob(".*.new"))


def test_configure_records_step_zero_decisions_and_keeps_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, repository, _ = _pipeline(tmp_path, monkeypatch)

    shown = run("configure", code=0, workspace_option=False)
    updated = run(
        "configure",
        "--database-strategy",
        "offline-assessment",
        "--target",
        "both",
        workspace_option=False,
    )
    run("configure", "--target", "sideways", code=2, workspace_option=False)

    text = (repository / "config" / "migration.yaml").read_text(encoding="utf-8")
    assert shown["status"] == "needs_attention" and shown["config_created"] is True
    assert shown["database_strategy"] is None and shown["target_for_all_reports"] is None
    assert updated["status"] == "ready" and updated["config_updated"] is True
    assert "  strategy: offline-assessment\n" in text
    assert "  all_reports: both\n" in text and "  default: null\n" in text
    assert "# null means not decided: `ora2pbi configure --defaults` sets oracle-retained." in text


def test_configure_defaults_fill_only_empty_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ora2pbi.cli as cli

    run, repository, _ = _pipeline(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "detect_language", lambda: "en-AU")

    first = run("configure", "--defaults", "--target", "both", code=0, workspace_option=False)
    monkeypatch.setattr(cli, "detect_language", lambda: None)
    second = run("configure", "--defaults", code=0, workspace_option=False)

    assert first["status"] == "ready"
    assert first["database_strategy"] == "oracle-retained"
    assert (first["target_for_all_reports"], first["default_target"]) == ("both", None)
    assert (first["language"], first["default_page_size"]) == ("en-AU", "letter")
    assert first["defaults_applied"] == {
        "database_strategy": "default",
        "language": "computer",
        "default_page_size": "default",
    }
    assert second["defaults_applied"] == {} and second["language"] == "en-AU"
    assert "  all_reports: both\n" in (repository / "config" / "migration.yaml").read_text(
        encoding="utf-8"
    )


def test_a_stated_target_applies_to_every_report_until_the_assessment_chooses_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, repository, _ = _pipeline(tmp_path, monkeypatch)
    config = repository / "config" / "migration.yaml"
    run("init", "--examples")
    # A configuration file from a version without all_reports still accepts a stated target.
    config.write_text(config.read_text(encoding="utf-8").replace("  all_reports: null\n", ""))
    run("configure", "--defaults", "--target", "both", workspace_option=False)
    run("discover")

    stated = run("assess")
    run("plan")
    plan = json.loads(
        (tmp_path / "workspace/output/migration-plan/plan.json").read_text(encoding="utf-8")
    )
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            "overrides: []",
            "overrides: [{report_id: RPT-0001, target: paginated, reason: Synthetic}]",
        ),
        encoding="utf-8",
    )
    overridden = run("assess")
    chosen = run("configure", "--target", "auto", workspace_option=False)
    automatic = run("assess")

    total = stated["counts"]["reports_total"]
    assert total > 1 and stated["counts"]["target_both"] == total
    assert {item["target"] for item in plan["reports"]} == {"both"}
    assert overridden["counts"]["target_both"] == total - 1
    assert (chosen["target_for_all_reports"], chosen["default_target"]) == (None, "paginated")
    assert automatic["counts"]["target_interactive"] and automatic["counts"]["target_paginated"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("en-AU", "en-AU"),
        ("en_GB.UTF-8", "en-GB"),
        ("zh-Hans-CN", "zh-CN"),
        ("de", "de"),
        ("C", None),
        ("English_Australia", None),
        (None, None),
    ],
)
def test_computer_locales_become_language_tags(value: str | None, expected: str | None) -> None:
    from ora2pbi.config import normalise_language

    assert normalise_language(value) == expected


def test_configure_adds_language_and_page_size_to_an_older_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, repository, _ = _pipeline(tmp_path, monkeypatch)
    run("configure", code=0, workspace_option=False)
    config = repository / "config" / "migration.yaml"
    text = config.read_text(encoding="utf-8")
    config.write_text(text[: text.index("\nconversion:")] + "\n", encoding="utf-8")

    run("configure", "--language", "english", code=2, workspace_option=False)
    run("configure", "--page-size", "legal", code=2, workspace_option=False)
    shown = run(
        "configure", "--language", "en-AU", "--page-size", "a4", code=0, workspace_option=False
    )

    assert shown["language"] == "en-AU" and shown["default_page_size"] == "a4"
    assert "conversion:\n  language: en-AU\n  default_page_size: a4\n" in config.read_text(
        encoding="utf-8"
    )


def test_init_examples_refuses_input_folders_that_hold_other_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _, workspace = _pipeline(tmp_path, monkeypatch)
    customer = workspace / "input" / "oracle-reports" / "customer-report.xml"
    customer.parent.mkdir(parents=True)
    customer.write_text("<report/>", encoding="utf-8")

    run("init", "--examples", code=2)

    assert sorted(path.name for path in customer.parent.iterdir()) == [
        ".gitkeep",
        "customer-report.xml",
    ]


_REPORTS_12C = """<?xml version="1.0" encoding="WINDOWS-1252" ?>
<report name="SYNTHETIC_12C" DTDVersion="9.0.2.0.10">
  <data>
    <dataSource name="Q_1">
      <select><![CDATA[SELECT region, item, amount FROM synthetic.sales ORDER BY region]]></select>
      <displayInfo x="1.0" y="1.0" width="0.7" height="0.2"/>
      <group name="G_REGION">
        <summary name="CS_TOTAL" source="amount" function="sum" reset="G_REGION"
         compute="report"/>
        <dataItem name="region" datatype="vchar2">
          <dataDescriptor expression="region" order="1"/>
          <dataItemPrivate adtName="" schemaName=""/>
        </dataItem>
      </group>
      <group name="G_ITEM">
        <dataItem name="item" datatype="vchar2"/>
        <dataItem name="amount" oracleDatatype="number"/>
      </group>
    </dataSource>
  </data>
  <layout>
  <section name="main" width="13.00000" height="8.50000" orientation="landscape">
    <body width="12.00000" height="6.50000">
      <location x="0.50000" y="1.00000"/>
      <frame name="M_G_REGION_GRPFR">
        <geometryInfo x="0.0" y="0.0" width="7.5" height="1.25"/>
        <text name="B_HEADING">
          <textSettings justify="center"/>
          <geometryInfo x="0.0" y="0.0" width="7.5" height="0.25"/>
          <textSegment><font face="Arial" size="12" bold="yes"/>
            <string><![CDATA[Sales by region]]></string></textSegment>
        </text>
        <repeatingFrame name="R_G_REGION" source="G_REGION" printDirection="down">
          <geometryInfo x="0.0" y="0.25" width="7.5" height="1.0"/>
          <generalLayout verticalElasticity="expand"/>
          <field name="F_region" source="region" alignment="start">
            <font face="Arial" size="10" bold="yes"/>
            <geometryInfo x="0.0" y="0.25" width="2.0" height="0.25"/>
          </field>
          <text name="B_ITEM">
            <geometryInfo x="0.0" y="0.5" width="1.0" height="0.1875"/>
            <visualSettings lineForegroundColor="red"/>
            <textSegment><font face="Arial" size="10" bold="yes"/>
              <string><![CDATA[Item]]></string></textSegment>
          </text>
          <text name="B_AMOUNT">
            <textSettings justify="end"/>
            <geometryInfo x="6.5" y="0.5" width="1.0" height="0.1875"/>
            <textSegment><font face="Arial" size="10" bold="yes"/>
              <string><![CDATA[Amount]]></string></textSegment>
          </text>
          <line name="B_RULE" arrow="none">
            <geometryInfo x="0.0" y="0.6875" width="7.5" height="0.0"/>
            <visualSettings linePattern="solid"/>
            <points><point x="0.0" y="0.6875"/><point x="7.5" y="0.6875"/></points>
          </line>
          <repeatingFrame name="R_G_ITEM" source="G_ITEM" printDirection="down">
            <geometryInfo x="0.0" y="0.75" width="7.5" height="0.1875"/>
            <field name="F_item" source="item" alignment="start">
              <font face="Courier New" size="9"/>
              <geometryInfo x="0.0" y="0.75" width="6.0" height="0.1875"/>
            </field>
            <field name="F_amount" source="amount" formatMask="NNNGNN0" alignment="end">
              <font face="Arial" size="9"/>
              <geometryInfo x="6.5" y="0.75" width="1.0" height="0.1875"/>
              <visualSettings linePattern="solid" lineForegroundColor="blue"/>
            </field>
          </repeatingFrame>
          <field name="F_total" source="CS_TOTAL" alignment="end">
            <font face="Arial" size="10"/>
            <geometryInfo x="6.5" y="1.0" width="1.0" height="0.1875"/>
          </field>
        </repeatingFrame>
      </frame>
    </body>
    <margin>
      <text name="B_TITLE">
        <textSettings justify="center"/>
        <geometryInfo x="0.5" y="0.25" width="12.0" height="0.3125"/>
        <textSegment><font face="Arial" size="14" bold="yes"/>
          <string><![CDATA[Synthetic title]]></string></textSegment>
      </text>
      <text name="B_PAGE">
        <geometryInfo x="6.0" y="7.75" width="1.5" height="0.1875"/>
        <textSegment><font face="Arial" size="10"/>
          <string><![CDATA[Page &<PageNumber> of &<TotalPages>]]></string></textSegment>
      </text>
    </margin>
  </section>
  </layout>
  <webSource><![CDATA[<html></html>]]></webSource>
  <reportPrivate defaultReportType="tabular"/>
</report>
"""


def test_reports_12c_layout_follows_oracle_positions_fonts_and_lines(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-12c.xml"
    source.write_text(_REPORTS_12C, encoding="utf-8")
    crd = convert_xml_to_crd(
        source,
        "RPT-0001",
        "oracle-reports/synthetic-12c.xml",
        "xml",
        hashlib.sha256(source.read_bytes()).hexdigest(),
        DiscoveryConfig(),
        build_catalogue(EXAMPLES / "database-schema"),
    )
    result = generate_rdl(crd)
    root = etree.fromstring(result.rdl)
    ns = {"r": RDL_NAMESPACE}

    def textbox(value: str) -> etree._Element:
        return next(
            box
            for box in root.iterfind(".//r:Textbox", ns)
            if "".join(box.xpath(".//r:Value/text()", namespaces=ns)) == value
        )

    def style(box: etree._Element, path: str) -> str | None:
        return box.findtext(path, namespaces=ns)

    assert crd.unknown_elements == []
    assert (crd.report.page.width, crd.report.page.height) == (13.0, 8.5)
    assert check_rdl(result.rdl, crd, result.trace, None).levels["L0"] == "pass"
    assert root.findtext(".//r:Page/r:PageWidth", namespaces=ns) == "13in"
    assert root.findtext(".//r:Page/r:LeftMargin", namespaces=ns) == "0.5in"
    widths = [item.text for item in root.iterfind(".//r:TablixColumn/r:Width", ns)]
    assert widths == ["1in", "1in", "4in", "0.5in", "1in"]
    heading = textbox("Sales by region")
    assert heading.getparent().findtext("r:ColSpan", namespaces=ns) == "5"
    assert style(heading, ".//r:Paragraph/r:Style/r:TextAlign") == "Center"
    amount_label = textbox("Amount")
    assert style(amount_label, ".//r:Paragraph/r:Style/r:TextAlign") == "Right"
    assert amount_label.find("r:Style/r:BottomBorder", ns) is not None
    assert not any(
        "".join(box.xpath(".//r:Value/text()", namespaces=ns)) in {"item", "amount"}
        for box in root.iterfind(".//r:Textbox", ns)
    )
    amount = textbox("=Fields!amount.Value")
    assert style(amount, ".//r:TextRun/r:Style/r:Format") == "###,##0"
    assert style(amount, "r:Style/r:LeftBorder/r:Color") == "Blue"
    item = textbox("=Fields!item.Value")
    assert style(item, ".//r:TextRun/r:Style/r:FontFamily") == "Courier New"
    assert style(item, ".//r:TextRun/r:Style/r:FontSize") == "9pt"
    textbox('=Sum(Fields!amount.Value, "G_REGION")')
    assert root.find(".//r:PageHeader//r:Textbox", ns) is textbox("Synthetic title")
    page = textbox('="Page " & Globals!PageNumber & " of " & Globals!TotalPages')
    assert page.getparent().getparent().tag == f"{{{RDL_NAMESPACE}}}PageFooter"


def _synthetic_12c(
    tmp_path: Path, *edits: Callable[[str], str]
) -> CommonReportDefinition:
    text = _REPORTS_12C
    for edit in edits:
        text = edit(text)
    source = tmp_path / "synthetic-12c.xml"
    source.write_text(text, encoding="utf-8")
    return convert_xml_to_crd(
        source,
        "RPT-0001",
        "oracle-reports/synthetic-12c.xml",
        "xml",
        hashlib.sha256(source.read_bytes()).hexdigest(),
        DiscoveryConfig(),
        build_catalogue(EXAMPLES / "database-schema"),
    )


def test_heading_rows_above_one_group_repeat_together(tmp_path: Path) -> None:
    crd = _synthetic_12c(
        tmp_path,
        _replace(
            "<string><![CDATA[Amount]]></string></textSegment>",
            "<string><![CDATA[Amount]]></string></textSegment>\n"
            '            <advancedLayout printObjectOnPage="allPage"/>',
        ),
    )

    result = generate_rdl(crd)

    root = etree.fromstring(result.rdl)
    settings = [
        [
            member.findtext("r:RepeatOnNewPage", namespaces=_NS)
            for member in members.iterfind("r:TablixMember", _NS)
            if member.findtext("r:KeepWithGroup", namespaces=_NS) == "After"
        ]
        for members in root.iterfind(".//r:TablixMembers", _NS)
    ]
    assert ["true", "true"] in settings
    assert all(len(set(run)) <= 1 for run in settings)
    assert "HEADING_ROWS_REPEATED_TOGETHER" in {item.code for item in result.findings}

    first = next(root.iter(f"{{{RDL_NAMESPACE}}}RepeatOnNewPage"))
    group = next(
        item
        for item in root.iter(f"{{{RDL_NAMESPACE}}}RepeatOnNewPage")
        if item.getparent().getparent() is not first.getparent().getparent()
    )
    group.text = "false"
    checks = check_rdl(etree.tostring(root), crd, result.trace)
    assert "RDL_REPEAT_ON_NEW_PAGE_MISMATCH" in {item.code for item in checks.checks}


def test_fields_named_in_text_become_values_or_visible_placeholders(tmp_path: Path) -> None:
    crd = _synthetic_12c(
        tmp_path,
        _replace("<data>", '<data><userParameter name="P_TITLE" datatype="character"/>'),
        _replace("<![CDATA[Item]]>", "<![CDATA[Item for &<REGION> by R&D]]>"),
        _replace("<![CDATA[Synthetic title]]>", "<![CDATA[Sales: &P_TITLE]]>"),
    )

    result = generate_rdl(crd)

    values = _values(etree.fromstring(result.rdl))
    statuses = {entry.trace_id.rsplit("/", 1)[-1]: entry.status for entry in result.trace}
    assert "Item for [Manual: REGION] by R&D" in values
    assert '="Sales: " & Parameters!P_TITLE.Value' in values
    assert (statuses["B_ITEM"], statuses["B_TITLE"]) == ("manual", "auto")
    assert "TEXT_REFERENCE_NOT_CONVERTED" in {item.code for item in result.findings}


_HOSTILE_REPORT = """<report name="SYNTHETIC"><data>
  <userParameter name="P_NUMBER" datatype="number" initialValue="nan"><listOfValues>
    <item value="1}]&#10;&#10;expression Evil = 1&#10;&#10;expression Pad = 1 meta [L={2"/>
    <item value="7" display="=1+1"/></listOfValues></userParameter>
  <userParameter name="P_TEXT" datatype="character" initialValue="=1+1"/>
  <userParameter name="P_SPACE" datatype="character" initialValue=" =1+1"/>
  <dataSource name="Q_1"><select>select s from synthetic.t where s = :P_TEXT</select>
    <group name="G_1"><dataItem name="S" datatype="vchar2"/>
      <formula name="CF_QUOTE" datatype="character"><textSource>
        begin return decode(:S, 'x', '\u201d &amp; Evil &amp; \u201c', :S); end;</textSource>
      </formula>
      <formula name="CF_WIDE" datatype="character"><textSource>
        begin return nvl(:S, '\uff02 &amp; Evil &amp; \uff02'); end;</textSource></formula>
      <formula name="CF_LINES" datatype="character"><textSource>
        begin return decode(:S, 'x', 'a

\tmeasure Evil = 1', :S); end;</textSource></formula>
    </group></dataSource></data></report>"""


def test_report_text_never_becomes_code_in_generated_files(tmp_path: Path) -> None:
    source = tmp_path / "hostile.xml"
    source.write_text(_HOSTILE_REPORT, encoding="utf-8")
    crd = convert_xml_to_crd(
        source, "RPT-0001", "oracle-reports/hostile.xml", "xml", "0" * 64, DiscoveryConfig(),
        build_catalogue(EXAMPLES / "database-schema"),
    )

    report = generate_rdl(crd)
    project = generate_pbip(crd, "hostile")

    root = etree.fromstring(report.rdl)
    texts = [element.text or "" for element in root.iter() if isinstance(element.tag, str)]
    assert not any(text.lstrip() == "=1+1" for text in texts) and '=" =1+1"' in texts
    assert texts.count('="=1+1"') == 2, "the default value and the label in the list"
    calculated = [text for text in texts if "ChrW" in text]
    assert len(calculated) == 3
    assert not re.search("[\u201c\u201d\uff02\n]", "".join(calculated))
    model = "hostile.SemanticModel/definition/"
    expressions = project.files[model + "expressions.tmdl"].decode("utf-8")
    table = project.files[model + "tables/Q_1.tmdl"].decode("utf-8")
    assert "Evil" not in expressions and "List = {7}" in expressions
    assert "expression P_NUMBER = null " in expressions
    assert not re.search(r"(?m)^\s*measure Evil", table) and "UNICHAR(10)" in table
    for findings in (report.findings, project.findings):
        codes = {item.code for item in findings}
        assert {"PARAMETER_LOV_NOT_CONVERTED", "PARAMETER_DEFAULT_NOT_CONVERTED"} <= codes


def test_layout_text_and_fonts_that_start_with_an_equals_sign_stay_text(tmp_path: Path) -> None:
    crd = _synthetic_12c(
        tmp_path,
        _replace("<![CDATA[Item]]>", "<![CDATA[Total\n=====]]>"),
        _replace('<font face="Arial" size="12" bold="yes"/>', '<font face="=Evil" size="12"/>'),
    )

    root = etree.fromstring(generate_rdl(crd).rdl)

    fonts = root.xpath(".//r:FontFamily/text()", namespaces=_NS)
    assert "Total" in _values(root) and '="====="' in _values(root)
    assert '="=Evil"' in fonts and "=Evil" not in fonts


def _values(box: etree._Element) -> list[str]:
    return [str(value) for value in box.xpath(".//r:Value/text()", namespaces=_NS)]


def test_reports_12c_pagination_elasticity_and_multiline_text(tmp_path: Path) -> None:
    crd = _synthetic_12c(
        tmp_path,
        _replace(
            '<repeatingFrame name="R_G_REGION" source="G_REGION" printDirection="down">',
            '<repeatingFrame name="R_G_REGION" source="G_REGION" printDirection="down" '
            'maxRecordsPerPage="1">',
        ),
        _replace(
            '<generalLayout verticalElasticity="expand"/>',
            '<generalLayout verticalElasticity="expand" pageProtect="yes"/>',
        ),
        _replace(
            "<string><![CDATA[Amount]]></string></textSegment>",
            "<string><![CDATA[Total\n\n]]></string></textSegment>\n"
            "            <textSegment><font face=\"Arial\" size=\"10\" bold=\"yes\"/>\n"
            "              <string><![CDATA[Amount]]></string></textSegment>\n"
            '            <advancedLayout printObjectOnPage="allPage"/>',
        ),
        _replace(
            '<geometryInfo x="0.0" y="0.75" width="6.0" height="0.1875"/>',
            '<geometryInfo x="0.0" y="0.75" width="6.0" height="0.1875"/>\n'
            '              <generalLayout verticalElasticity="variable"/>',
        ),
    )
    result = generate_rdl(crd)
    root = etree.fromstring(result.rdl)
    boxes = list(root.iterfind(".//r:Textbox", _NS))

    def textbox(values: list[str]) -> etree._Element:
        return next(box for box in boxes if _values(box) == values)

    assert check_rdl(result.rdl, crd, result.trace, None).levels["L0"] == "pass"
    region = next(
        member
        for member in root.iterfind(".//r:TablixMember", _NS)
        if member.find("r:Group", _NS) is not None
        and member.find("r:Group", _NS).get("Name") == "G_REGION"
    )
    assert region.findtext("r:Group/r:PageBreak/r:BreakLocation", namespaces=_NS) == "Between"
    assert region.findtext("r:KeepTogether", namespaces=_NS) == "true"
    assert any(finding.code == "PAGE_BREAK_PER_RECORD" for finding in result.findings)
    heading = textbox(["Total", "Amount"])
    assert len(heading.findall(".//r:Paragraph", _NS)) == 2
    assert root.xpath(
        ".//r:TablixMember[r:RepeatOnNewPage='true']", namespaces=_NS
    ), "the row with an allPage object repeats on every page"
    item = textbox(["=Fields!item.Value"])
    assert item.findtext("r:CanGrow", namespaces=_NS) == "true"
    assert item.findtext("r:CanShrink", namespaces=_NS) == "true"
    assert textbox(["=Fields!amount.Value"]).findtext("r:CanGrow", namespaces=_NS) == "false"


def test_data_extract_profile_and_language_shape_the_export(tmp_path: Path) -> None:
    crd = _synthetic_12c(tmp_path)

    faithful = generate_rdl(crd)
    extract = generate_rdl(crd, GenerationOptions(language="en-AU", profile="data-extract"))
    root = etree.fromstring(extract.rdl)
    names = [
        box.findtext("r:DataElementName", namespaces=_NS)
        for box in root.iterfind(".//r:Textbox", _NS)
        if box.find("r:DataElementName", _NS) is not None
    ]

    assert etree.fromstring(faithful.rdl).findtext("r:Language", namespaces=_NS) == "en-US"
    assert any(f.code == "REPORT_LANGUAGE_DEFAULTED" for f in faithful.findings)
    assert root.findtext("r:Language", namespaces=_NS) == "en-AU"
    assert check_rdl(extract.rdl, crd, extract.trace, None).levels["L0"] == "pass"
    assert {"region", "item", "amount"} <= {name.casefold() for name in names if name}
    assert root.xpath(".//r:Textbox[r:DataElementOutput='NoOutput']", namespaces=_NS)
    assert any(f.code == "DATA_EXTRACT_PROFILE" for f in extract.findings)


def test_data_extract_profile_widens_the_page_to_fit_every_column(tmp_path: Path) -> None:
    crd = _synthetic_12c(
        tmp_path,
        _replace(
            '<section name="main" width="13.00000" height="8.50000" orientation="landscape">',
            '<section name="main" width="2.50000" height="8.50000" orientation="portrait">',
        ),
        _replace(
            '<body width="12.00000" height="6.50000">', '<body width="1.50000" height="6.50000">'
        ),
    )

    result = generate_rdl(crd, GenerationOptions(profile="data-extract"))
    root = etree.fromstring(result.rdl)
    codes = {check.code for check in check_rdl(result.rdl, crd, result.trace, None).checks}

    assert any(f.code == "EXTRACT_PAGE_WIDENED" for f in result.findings)
    assert root.findtext(".//r:ReportSection/r:Width", namespaces=_NS) == "4in"
    assert root.findtext(".//r:Page/r:PageWidth", namespaces=_NS) == "5in"
    assert not codes & {"PBI_ITEM_WIDER_THAN_BODY", "PBI_BODY_WIDER_THAN_PAGE"}


def test_sparse_layouts_and_clipped_page_items_are_flagged(tmp_path: Path) -> None:
    crd = _synthetic_12c(
        tmp_path,
        lambda text: re.sub(
            r'<repeatingFrame name="R_G_ITEM".*?</repeatingFrame>', "", text, flags=re.S
        ),
        _replace(
            '<geometryInfo x="6.0" y="7.75" width="1.5" height="0.1875"/>',
            '<geometryInfo x="11.0" y="7.75" width="1.9" height="0.1875"/>',
        ),
    )
    result = generate_rdl(crd)
    codes = {check.code for check in check_rdl(result.rdl, crd, result.trace, None).checks}

    assert any(f.code == "LAYOUT_LOOKS_LIKE_DATA_EXTRACT" for f in result.findings)
    assert "PBI_PAGE_ITEM_OUTSIDE_WIDTH" in codes


def test_reports_named_as_extracts_are_listed_until_a_profile_is_chosen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, repository, workspace = _pipeline(tmp_path, monkeypatch)
    reports = workspace / "input" / "oracle-reports"
    reports.mkdir(parents=True)
    shutil.copyfile(
        EXAMPLES / "oracle-reports" / "simple-tabular.xml", reports / "SYNTHETIC_KPI_CSV.xml"
    )
    run("configure", "--defaults", "--language", "en-AU", workspace_option=False)
    for command in ("discover", "assess", "plan", "convert"):
        run(command)
    summary = workspace / "output" / "README.md"
    listed = summary.read_text(encoding="utf-8")
    config = repository / "config" / "migration.yaml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            "profiles: []",
            "profiles: [{report_id: RPT-0001, profile: faithful, reason: Synthetic}]",
        ),
        encoding="utf-8",
    )
    run("convert")

    assert "**May be CSV or data extracts:** SYNTHETIC_KPI_CSV." in listed
    assert "- **Report language:** `en-AU`\n" in listed
    assert "- **Page size for reports that set none:** `letter`\n" in listed
    assert "May be CSV or data extracts" not in summary.read_text(encoding="utf-8")


def test_reports_are_named_after_their_oracle_source() -> None:
    from ora2pbi.naming import report_names, with_names

    names = report_names(
        [
            ("RPT-0001", "SALES_SUMMARY"),
            ("RPT-0002", "DAILY"),
            ("RPT-0003", "daily"),
            ("RPT-0004", "MONTH/END"),
            ("RPT-0005", ""),
        ]
    )

    assert names == {
        "RPT-0001": "SALES_SUMMARY",
        "RPT-0002": "DAILY_RPT-0002",
        "RPT-0003": "daily_RPT-0003",
        "RPT-0004": "MONTH_END",
        "RPT-0005": "RPT-0005",
    }
    assert with_names("RPT-0001 depends on `RPT-0002:G_1`", names) == (
        "SALES_SUMMARY depends on `DAILY_RPT-0002:G_1`"
    )


_PILOT_PATTERNS = """<?xml version="1.0" encoding="WINDOWS-1252" ?>
<report name="SYNTHETIC_PILOT" DTDVersion="9.0.2.0.10">
  <data>
    <userParameter name="P_DATE_FROM" datatype="character"><comment>DD-MM-YYYY</comment>
    </userParameter>
    <userParameter name="P_OPERATOR_ID" datatype="number" initialValue="0"/>
    <dataSource name="Q_HEADINGS">
      <select><![CDATA[select :p_date_from from dual]]></select>
      <group name="G_HEADINGS">
        <dataItem name="p_period_start1" datatype="vchar2">
          <dataDescriptor expression=": p_date_from" descriptiveExpression=":P_DATE_FROM"
           order="1"/>
        </dataItem>
      </group>
    </dataSource>
    <dataSource name="Q_SALES">
      <select><![CDATA[WITH recent AS (
  SELECT region, amount FROM synthetic.sales WHERE sale_date >= :CF_PERIOD_START)
SELECT region, amount FROM recent
UNION ALL
SELECT 'ALL', 0 FROM dual]]></select>
      <group name="G_SALES">
        <summary name="CS_TOTAL" source="amount" function="sum" reset="report"
         compute="report"/>
        <dataItem name="region" datatype="vchar2"/>
        <dataItem name="amount" oracleDatatype="number"/>
        <formula name="CF_RUNNING" source="cf_runningformula" datatype="number"/>
      </group>
    </dataSource>
    <formula name="CF_PERIOD_START" source="cf_period_startformula" datatype="date"/>
    <formula name="CF_PRINTED_BY" source="cf_printed_byformula" datatype="character"/>
    <formula name="CF_BRANCHING" source="cf_branchingformula" datatype="number"/>
  </data>
  <layout>
  <section name="main" width="8.50000" height="11.00000">
    <body width="7.50000" height="9.00000">
      <location x="0.50000" y="1.00000"/>
      <frame name="M_SHARED">
        <geometryInfo x="0.0" y="0.0" width="7.5" height="1.5"/>
        <repeatingFrame name="R_HEADINGS" source="G_HEADINGS" printDirection="down">
          <geometryInfo x="0.0" y="0.0" width="7.5" height="0.25"/>
          <field name="F_HEADING" source="p_period_start1" alignment="start">
            <font face="Arial" size="10"/>
            <geometryInfo x="0.0" y="0.0" width="2.0" height="0.25"/>
          </field>
        </repeatingFrame>
        <repeatingFrame name="R_SALES" source="G_SALES" printDirection="down">
          <geometryInfo x="0.0" y="0.5" width="7.5" height="0.25"/>
          <field name="F_REGION" source="region" alignment="start">
            <font face="Arial" size="10"/>
            <geometryInfo x="0.0" y="0.5" width="2.0" height="0.25"/>
          </field>
          <field name="F_AMOUNT" source="amount" alignment="end">
            <font face="Arial" size="10"/>
            <geometryInfo x="5.0" y="0.5" width="1.0" height="0.25"/>
          </field>
          <field name="F_RUNNING" source="CF_RUNNING" alignment="end">
            <font face="Arial" size="10"/>
            <geometryInfo x="6.5" y="0.5" width="1.0" height="0.25"/>
          </field>
        </repeatingFrame>
        <field name="F_TOTAL" source="CS_TOTAL" alignment="end">
          <font face="Arial" size="10"/>
          <geometryInfo x="5.0" y="1.0" width="1.0" height="0.25"/>
        </field>
      </frame>
    </body>
    <margin>
      <field name="F_FROM" source="CF_PERIOD_START" formatMask="DD/MM/YYYY">
        <font face="Arial" size="10"/>
        <geometryInfo x="0.5" y="0.25" width="2.0" height="0.25"/>
      </field>
      <field name="F_USER" source="CF_PRINTED_BY">
        <font face="Arial" size="10"/>
        <geometryInfo x="0.5" y="10.25" width="2.0" height="0.25"/>
      </field>
    </margin>
  </section>
  </layout>
  <programUnits>
    <function name="cf_period_startformula"><textSource><![CDATA[
function CF_PERIOD_STARTFormula return Date is
begin
  RETURN NVL(TO_DATE(:P_DATE_FROM,'DD-MM-YYYY'), TRUNC(ADD_MONTHS(SYSDATE,-1),'MONTH'));
end;]]></textSource></function>
    <function name="cf_printed_byformula"><textSource><![CDATA[
function CF_PRINTED_BYFormula return Char is
begin
  return synthetic_util_pkg.get_display_name(:P_OPERATOR_ID);
end;]]></textSource></function>
    <function name="cf_branchingformula"><textSource><![CDATA[
function CF_BRANCHINGFormula return Number is
begin
  if :P_OPERATOR_ID > 0 then return 1; else return 0; end if;
end;]]></textSource></function>
    <function name="cf_runningformula"><textSource><![CDATA[
function CF_RUNNINGFormula return Number is
begin
  return nvl(:cf_running, 0) + :amount;
end;]]></textSource></function>
  </programUnits>
</report>
"""


def test_pilot_patterns_convert_without_placeholders(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-pilot.xml"
    source.write_text(_PILOT_PATTERNS, encoding="utf-8")
    crd = convert_xml_to_crd(
        source,
        "RPT-0001",
        "oracle-reports/synthetic-pilot.xml",
        "xml",
        hashlib.sha256(source.read_bytes()).hexdigest(),
        DiscoveryConfig(),
        build_catalogue(EXAMPLES / "database-schema"),
    )
    result = generate_rdl(crd)
    root = etree.fromstring(result.rdl)
    ns = {"r": RDL_NAMESPACE}
    queries = {query.name: query for query in crd.data_model.queries}
    statuses = {entry.trace_id.rsplit("/", 1)[-1]: entry.status for entry in result.trace}

    def values(path: str) -> list[str]:
        return [
            "".join(box.xpath(".//r:Value/text()", namespaces=ns))
            for box in root.iterfind(path, ns)
        ]

    def dataset(name: str) -> etree._Element:
        return next(item for item in root.iterfind(".//r:DataSet", ns) if item.get("Name") == name)

    # Oracle <comment> notes are metadata; UNION ALL, CTEs and DUAL are understood.
    assert crd.unknown_elements == []
    assert queries["Q_SALES"].parse_status == "parsed"
    assert queries["Q_SALES"].tables == ["SYNTHETIC.SALES"]
    assert queries["Q_SALES"].selected_columns == ["REGION", "AMOUNT"]
    assert queries["Q_HEADINGS"].catalogue_status == "resolved"
    heading_item = next(
        item for item in crd.data_model.data_items if item.name == "p_period_start1"
    )
    assert heading_item.select_column_ref == ":P_DATE_FROM"

    # A formula used as a query bind is evaluated by Oracle in a hidden parameter.
    parameter = next(
        item for item in root.iterfind(".//r:ReportParameter", ns)
        if item.get("Name") == "CF_PERIOD_START"
    )
    assert parameter.findtext("r:Hidden", namespaces=ns) == "true"
    assert parameter.findtext("r:DataType", namespaces=ns) == "DateTime"
    assert parameter.findtext(".//r:DataSetName", namespaces=ns) == "CF_PERIOD_START_Value"
    value_sql = dataset("CF_PERIOD_START_Value").findtext(".//r:CommandText", namespaces=ns)
    assert value_sql == (
        "SELECT NVL(TO_DATE(:P_DATE_FROM,'DD-MM-YYYY'), TRUNC(ADD_MONTHS(SYSDATE,-1),'MONTH')) "
        "AS ORA2PBI_VALUE FROM DUAL"
    )
    sales = dataset("Q_SALES")
    assert sales.findtext(".//r:CommandText", namespaces=ns) == queries["Q_SALES"].sql.strip()
    assert [
        (item.get("Name"), item.findtext("r:Value", namespaces=ns))
        for item in sales.iterfind(".//r:QueryParameter", ns)
    ] == [(":CF_PERIOD_START", "=Parameters!CF_PERIOD_START.Value")]
    assert b"=Nothing" not in result.rdl
    assert values(".//r:PageHeader//r:Textbox") == ["=Parameters!CF_PERIOD_START.Value"]
    assert values(".//r:PageFooter//r:Textbox") == ["=Parameters!CF_PRINTED_BY.Value"]
    assert "FORMULA_CALLS_DATABASE_FUNCTION" in {item.code for item in result.findings}
    assert statuses["CF_BRANCHING"] == "manual"

    # A summary in a frame shared by two queries appears only in its own query's table.
    tables = {table.get("Name"): table for table in root.iterfind(".//r:Tablix", ns)}
    heading_values = values(".//r:Tablix[@Name='Q_HEADINGS_Table']//r:Textbox")
    sales_values = values(".//r:Tablix[@Name='Q_SALES_Table']//r:Textbox")
    assert set(tables) == {"Q_HEADINGS_Table", "Q_SALES_Table"}
    assert not any("Sum(" in value or value.startswith("[Manual") for value in heading_values)
    assert '=Sum(Fields!amount.Value, "Q_SALES")' in sales_values
    assert '=RunningValue(Fields!amount.Value, Sum, "Q_SALES")' in sales_values
    assert statuses["CF_RUNNING"] == "auto"
    assert check_rdl(result.rdl, crd, result.trace, None).levels["L0"] == "pass"


@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (
            {"node": "binary", "operator": "gt", "left": _AMOUNT, "right": _number(100)},
            "NOT ISBLANK('T'[AMOUNT]) && 'T'[AMOUNT] > 100",
        ),
        (
            {
                "node": "unary",
                "operator": "not",
                "operand": {
                    "node": "binary",
                    "operator": "gt",
                    "left": _AMOUNT,
                    "right": _number(1),
                },
            },
            "NOT ISBLANK('T'[AMOUNT]) && 'T'[AMOUNT] <= 1",
        ),
        (
            {"node": "function", "name": "nvl", "arguments": [_AMOUNT, _number(0)]},
            "COALESCE('T'[AMOUNT], 0)",
        ),
        (
            {
                "node": "function",
                "name": "nvl",
                "arguments": [
                    {"node": "binary", "operator": "add", "left": _AMOUNT, "right": _number(1)},
                    _number(0),
                ],
            },
            "COALESCE(IF(ISBLANK('T'[AMOUNT]), BLANK(), 'T'[AMOUNT] + 1), 0)",
        ),
        (
            {"node": "binary", "operator": "modulo", "left": _number(7), "right": _AMOUNT},
            "IF('T'[AMOUNT] = 0, 7, SIGN(7) * MOD(ABS(7), ABS('T'[AMOUNT])))",
        ),
        (
            {"node": "binary", "operator": "modulo", "left": _AMOUNT, "right": _number(3)},
            "SIGN('T'[AMOUNT]) * MOD(ABS('T'[AMOUNT]), 3)",
        ),
        (
            {"node": "format", "mask": "DD/MM/YYYY", "value": _AMOUNT},
            "IF(ISBLANK('T'[AMOUNT]), BLANK(), FORMAT('T'[AMOUNT], \"dd\\/MM\\/yyyy\"))",
        ),
    ],
)
def test_dax_keeps_sql_null_semantics(node: dict[str, Any], expected: str) -> None:
    assert render_dax(node, {"C_AMOUNT": "'T'[AMOUNT]"}, {}) == expected


@pytest.mark.parametrize("kind", ["modulo", "nvl"])
def test_nested_formulas_never_grow_into_huge_expressions(kind: str) -> None:
    node: dict[str, Any] = _AMOUNT
    for _ in range(30):
        if kind == "modulo":
            node = {"node": "binary", "operator": "modulo", "left": node, "right": _AMOUNT}
            continue
        total = {"node": "binary", "operator": "add", "left": node, "right": _number(1)}
        node = {"node": "function", "name": "nvl", "arguments": [total, _number(0)]}

    with pytest.raises(ExpressionError) as refused:
        render_dax(node, {"C_AMOUNT": "'T'[AMOUNT]"}, {})
    assert refused.value.reason_code == "FORMULA_TOO_COMPLEX"
    if kind == "nvl":
        with pytest.raises(ExpressionError):
            render_expression(node, {"C_AMOUNT": "AMOUNT"}, {})


def test_dax_refuses_masks_without_a_safe_format_string() -> None:
    with pytest.raises(ExpressionError) as error:
        render_dax({"node": "format", "mask": "L999D99", "value": _AMOUNT}, {"C_AMOUNT": "x"}, {})
    assert error.value.reason_code == "FORMAT_MASK_NOT_CONVERTED"


def _pilot_crd(tmp_path: Path) -> CommonReportDefinition:
    source = tmp_path / "synthetic-pilot.xml"
    source.write_text(_PILOT_PATTERNS, encoding="utf-8")
    return convert_xml_to_crd(
        source,
        "RPT-0001",
        "oracle-reports/synthetic-pilot.xml",
        "xml",
        hashlib.sha256(source.read_bytes()).hexdigest(),
        DiscoveryConfig(),
        build_catalogue(EXAMPLES / "database-schema"),
    )


def test_power_bi_project_keeps_oracle_sql_and_evaluates_formulas_in_oracle(
    tmp_path: Path,
) -> None:
    crd = _pilot_crd(tmp_path)

    result = generate_pbip(crd, "synthetic-pilot", GenerationOptions(language="en-AU"))
    files = {path: content.decode("utf-8") for path, content in result.files.items()}
    model = "synthetic-pilot.SemanticModel/definition/"
    sales = files[f"{model}tables/Q_SALES.tmdl"]
    headings = files[f"{model}tables/Q_HEADINGS.tmdl"]
    statuses = {entry.trace_id.rsplit("/", 1)[-1]: entry.status for entry in result.trace}
    codes = {finding.code for finding in result.findings}

    assert result == generate_pbip(crd, "synthetic-pilot", GenerationOptions(language="en-AU"))
    assert check_pbip(result.files, "synthetic-pilot", crd, result.trace).levels["L0"] == "pass"
    # The formula Oracle evaluates runs unchanged in DUAL; the query keeps its SQL.
    assert (
        'Value_CF_PERIOD_START = Oracle.Database(OracleServer, [Query = "SELECT NVL(TO_DATE("'
        " & Lit(P_DATE_FROM) & \",'DD-MM-YYYY'),"
    ) in sales
    assert 'WHERE sale_date >= " & Lit(Value_CF_PERIOD_START) & ")#(lf)SELECT region' in sales
    # Oracle names a bind column after its text, so the select list's names are restored.
    assert '{List.FirstN(Table.ColumnNames(Data), 1), {"P_DATE_FROM"}}' in headings
    assert "sourceColumn: P_DATE_FROM" in headings
    # A column Oracle sums is numeric even when the export gives no data type.
    assert "\tcolumn amount\n\t\tdataType: double" in sales
    assert "measure CS_TOTAL = SUM('Q_SALES'[amount])" in sales
    assert "\tculture: en-AU" in files[f"{model}model.tmdl"]
    assert "measure CF_PRINTED_BY_value = MAX('Report parameters'[CF_PRINTED_BY])" in files[
        f"{model}tables/Report_parameters.tmdl"
    ]
    assert statuses["CF_RUNNING"] == "manual" and "RUNNING_TOTAL_NOT_CONVERTED" in codes
    assert {"PARAMETER_SET_AT_REFRESH", "FORMULA_EVALUATED_IN_ORACLE"} <= codes
    assert "COLUMN_TYPE_ASSUMED" not in codes


def _break(path: str, old: str, new: str) -> Callable[[dict[str, bytes]], dict[str, bytes]]:
    def edit(files: dict[str, bytes]) -> dict[str, bytes]:
        key = next(item for item in files if item.endswith(path))
        return {**files, key: files[key].replace(old.encode(), new.encode())}

    return edit


@pytest.mark.parametrize(
    ("edit", "code"),
    [
        (_break("Q_SALES.tmdl", "column region", "column territory"), "PBIR_FIELD_UNRESOLVED"),
        (
            _break("Q_SALES.tmdl", "SUM('Q_SALES'[amount])", "SUM('Q_SALES'[cost])"),
            "DAX_REFERENCE_UNRESOLVED",
        ),
        (
            _break("expressions.tmdl", "expression P_DATE_FROM", "expression P_OTHER"),
            "M_PARAMETER_UNRESOLVED",
        ),
        (_break("pages.json", '"pageOrder": [', '"pageOrder": ["missing", '), "PBIR_PAGE_MISSING"),
        (_break("definition.pbir", ".SemanticModel", ".Model"), "PBIP_REFERENCE_BROKEN"),
        (
            _break("expressions.tmdl", "SET_ORACLE_NET_SERVICE_NAME", "Password=x"),
            "PBIP_CREDENTIALS_PRESENT",
        ),
        (
            lambda files: {key: value for key, value in files.items() if "version.json" not in key},
            "PBIP_REQUIRED_FILE_MISSING",
        ),
    ],
)
def test_project_checks_report_broken_projects(
    tmp_path: Path, edit: Callable[[dict[str, bytes]], dict[str, bytes]], code: str
) -> None:
    crd = _pilot_crd(tmp_path)
    result = generate_pbip(crd, "synthetic-pilot")

    checks = check_pbip(edit(result.files), "synthetic-pilot", crd, result.trace)

    assert code in {check.code for check in checks.checks if check.severity == "error"}
    assert not checks.passed


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "function CF_X return number is begin RETURN '10' - :P_X; end;",
            "SELECT '10' - :P_X AS ORA2PBI_VALUE FROM DUAL",
        ),
        (
            "function CF_X return char is begin return :P_X || ' a ;'; end;",
            "SELECT :P_X || ' a ;' AS ORA2PBI_VALUE FROM DUAL",
        ),
        ("function CF_X return char is begin return :P_X; -- note\n end;", None),
        (
            "function CF_X return number is begin return '1'; end;",
            "SELECT '1' AS ORA2PBI_VALUE FROM DUAL",
        ),
    ],
)
def test_oracle_evaluated_formulas_keep_literals_or_are_refused(
    tmp_path: Path, body: str, expected: str | None
) -> None:
    source = tmp_path / "synthetic.xml"
    source.write_text(
        _PILOT_PATTERNS.replace(
            "return synthetic_util_pkg.get_display_name(:P_OPERATOR_ID);\nend;",
            "",
        ).replace(
            "function CF_PRINTED_BYFormula return Char is\nbegin\n  ",
            body.replace(" CF_X ", " CF_PRINTED_BYFormula ").replace(":P_X", ":P_OPERATOR_ID"),
        ),
        encoding="utf-8",
    )
    crd = convert_xml_to_crd(
        source,
        "RPT-0001",
        "oracle-reports/synthetic.xml",
        "xml",
        hashlib.sha256(source.read_bytes()).hexdigest(),
        DiscoveryConfig(),
        build_catalogue(EXAMPLES / "database-schema"),
    )
    root = etree.fromstring(generate_rdl(crd).rdl)
    ns = {"r": RDL_NAMESPACE}
    commands = {
        item.get("Name"): item.findtext(".//r:CommandText", namespaces=ns)
        for item in root.iterfind(".//r:DataSet", ns)
    }

    expected_sql = None if expected is None else expected.replace(":P_X", ":P_OPERATOR_ID")
    assert commands.get("CF_PRINTED_BY_Value") == expected_sql


def test_stale_data_descriptors_are_not_trusted(tmp_path: Path) -> None:
    source = tmp_path / "synthetic.xml"
    source.write_text(
        _PILOT_PATTERNS.replace(
            'descriptiveExpression=":P_DATE_FROM"', 'descriptiveExpression="OLD_NAME"'
        ),
        encoding="utf-8",
    )
    crd = convert_xml_to_crd(
        source,
        "RPT-0001",
        "oracle-reports/synthetic.xml",
        "xml",
        hashlib.sha256(source.read_bytes()).hexdigest(),
        DiscoveryConfig(),
        build_catalogue(EXAMPLES / "database-schema"),
    )
    result = generate_rdl(crd)

    item = next(entry for entry in crd.data_model.data_items if entry.name == "p_period_start1")
    assert item.select_column_ref is None
    assert "FIELD_NOT_IN_SELECT_LIST" in {finding.code for finding in result.findings}

