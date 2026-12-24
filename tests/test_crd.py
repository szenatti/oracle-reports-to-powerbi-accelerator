from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from ora2pbi.crd.formula import ReferenceResolutionError, analyse_formula
from ora2pbi.crd.models import CommonReportDefinition, DerivedColumn, Geometry, QueryBindReference
from ora2pbi.crd.xml_to_crd import _select_aliases, build_crd, load_crd
from ora2pbi.discovery.catalog import build_catalogue
from ora2pbi.discovery.config import DiscoveryConfig
from ora2pbi.discovery.engine import discover
from ora2pbi.discovery.xml_census import census_xml

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples" / "oracle-reports" / "phase4-complete.xml"
_NEVER_AUTO_CODES = {
    "ORA_FORMULA_COMPLEX",
    "ORA_SUMMARY_PAGE_RESET",
    "ORA_SUMMARY_PERCENT_TOTAL",
}


def _fixture_crd() -> CommonReportDefinition:
    source_hash = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    census = census_xml(FIXTURE, DiscoveryConfig())
    return build_crd(
        report_id="RPT-0007",
        source_relative_path="oracle-reports/phase4-complete.xml",
        source_format="xml",
        source_hash=source_hash,
        census=census,
        catalogue=build_catalogue(ROOT / "examples" / "database-schema"),
    )


def _crd_from_xml(tmp_path: Path, content: str) -> CommonReportDefinition:
    source = tmp_path / "synthetic-crd.xml"
    source.write_text(content, encoding="utf-8")
    return build_crd(
        report_id="RPT-0099",
        source_relative_path="oracle-reports/synthetic-crd.xml",
        source_format="xml",
        source_hash=hashlib.sha256(source.read_bytes()).hexdigest(),
        census=census_xml(source, DiscoveryConfig()),
        catalogue=build_catalogue(ROOT / "examples" / "database-schema"),
    )


def _derived(crd: CommonReportDefinition) -> dict[str, DerivedColumn]:
    return {item.name: item for item in crd.data_model.derived_columns}


def _translation(column: DerivedColumn) -> tuple[str, str | None]:
    assert column.translation is not None
    return column.translation.status, column.translation.reason_code


def _assert_feature_codes_agree_with_statuses(crd: CommonReportDefinition) -> None:
    derived_ids = {item.id for item in crd.data_model.derived_columns}
    for feature in crd.features:
        if feature.code in _NEVER_AUTO_CODES:
            assert feature.status != "auto", feature
        if feature.trace_id in derived_ids and feature.status != "auto":
            assert feature.reason_code is not None, feature


def _resolve_synthetic(name: str) -> dict[str, Any]:
    if name.upper() not in {"A", "STATUS", "BASE_PAY", "BONUS_PAY"}:
        raise ReferenceResolutionError("FORMULA_REFERENCE_UNRESOLVED")
    return {"node": "column", "ref": f"RPT-0099:G/{name.upper()}", "name": name.upper()}


def test_phase4_crd_matches_golden_and_schema() -> None:
    crd = _fixture_crd()
    golden = ROOT / "tests" / "fixtures" / "phase4-complete.crd.json"

    assert crd.canonical_json() == golden.read_text(encoding="utf-8")
    assert CommonReportDefinition.model_validate_json(crd.canonical_json()) == crd
    schema = json.loads((ROOT / "schemas" / "crd" / "crd.schema.json").read_text())
    assert schema["properties"]["crdVersion"]["const"] == "1.0"
    _assert_feature_codes_agree_with_statuses(crd)


def test_crd_captures_catalogue_parameters_groups_and_loss() -> None:
    crd = _fixture_crd()

    assert {query.catalogue_status for query in crd.data_model.queries} == {"resolved"}
    status_parameter = next(item for item in crd.parameters if item.name == "P_STATUS")
    assert crd.data_model.queries[0].bind_references == [
        QueryBindReference(
            name="P_STATUS", kind="parameter", ref=status_parameter.trace_id, status="resolved"
        )
    ]
    assert crd.data_model.queries[0].lexical_params == ["P_ORDER_FILTER"]
    assert all(
        item.status == "resolved"
        for query in crd.data_model.queries
        for item in query.column_resolutions
    )
    assert {parameter.lov.type for parameter in crd.parameters if parameter.lov} == {
        "static",
        "sql",
    }
    groups = {group.name: group for group in crd.data_model.groups}
    assert groups["G_ORDER"].parent == groups["G_CUSTOMER"].id
    assert groups["G_CUSTOMER"].parent == groups["G_REGION"].id
    assert [groups[name].level for name in ("G_REGION", "G_CUSTOMER", "G_ORDER")] == [1, 2, 3]
    assert any(item.code == "UNKNOWN_SUMMARY_FUNCTION" for item in crd.findings)
    unknown_summary = next(
        item for item in crd.data_model.derived_columns if item.name == "CS_UNKNOWN"
    )
    assert unknown_summary.function == "median"
    assert unknown_summary.translation is not None
    assert unknown_summary.translation.status == "unsupported"
    assert any("futureElement" in item.path for item in crd.unknown_elements)
    assert any("futureChild" in item.path for item in crd.unknown_elements)
    assert crd.report.page.width == pytest.approx(8.5)
    assert crd.report.page.height == pytest.approx(11)
    assert crd.report.page.verification == "unverified"
    geometry = crd.layout.sections[1].children[0].children[1].geometry
    assert geometry is not None
    assert geometry.verification == "unverified"


def test_normalised_units_are_rounded_and_source_values_are_retained() -> None:
    crd = _fixture_crd()
    page = crd.report.page

    assert (page.width, page.height) == (8.5, 11.0)
    margins = page.margins
    assert (margins.top, margins.bottom, margins.left, margins.right) == (0.5, 0.5, 0.5, 0.5)
    assert page.source_attributes["topMargin"] == "1.27"
    frame = crd.layout.sections[1].children[0].children[1]
    assert frame.geometry == Geometry(x=1.0, y=2.0, width=7.0, height=0.5)
    assert frame.children[0].type == "geometryInfo"
    assert frame.children[0].attributes["x"] == "2.54"


def test_fixture_column_names_are_unique_and_link_references_resolve() -> None:
    crd = _fixture_crd()
    columns = [item.name for item in crd.data_model.data_items] + [
        item.name for item in crd.data_model.derived_columns
    ]
    items = {item.name: item for item in crd.data_model.data_items}
    groups = {group.name: group for group in crd.data_model.groups}
    queries = {query.name: query for query in crd.data_model.queries}
    link = crd.data_model.links[0]

    assert len({name.casefold() for name in columns}) == len(columns)
    assert not [item for item in crd.findings if item.code.startswith("DUPLICATE_")]
    assert (link.parent_group, link.parent_column) == (groups["G_ORDER"].id, items["ORDER_ID"].id)
    assert (link.child_query, link.child_column) == (queries["Q_LINES"].id, items["ORDER_ID1"].id)
    assert link.source_attributes["childColumn"] == "ORDER_ID1"
    assert not [item for item in crd.findings if item.code.startswith("DATA_LINK_")]


def test_formula_bind_references_resolve_to_columns_and_parameters(tmp_path: Path) -> None:
    crd = _crd_from_xml(
        tmp_path,
        """<report name="SYNTHETIC">
  <data>
    <dataSource name="Q_PAY"><select>SELECT 1 AS base_pay FROM dual</select>
      <group name="G_PAY">
        <dataItem name="BASE_PAY"/>
        <formula name="CF_GROSS" source="cf_grossformula"/>
        <formula name="CF_NET" source="CF_NETFORMULA"/>
      </group>
    </dataSource>
    <userParameter name="P_RATE"/>
  </data>
  <programUnits>
    <function name="CF_GROSSFORMULA"><textSource>function CF_GrossFormula return Number is
      begin return :base_pay * :p_rate; end;</textSource></function>
    <function name="cf_netformula"><textSource>function CF_NetFormula return Number is
      begin return :CF_GROSS - 1; end;</textSource></function>
  </programUnits>
</report>""",
    )
    derived = _derived(crd)
    base_pay = crd.data_model.data_items[0]
    rate = crd.parameters[0]
    gross = derived["CF_GROSS"].translation
    net = derived["CF_NET"].translation

    assert gross is not None and net is not None
    assert gross.expression == {
        "node": "binary",
        "operator": "multiply",
        "left": {"node": "column", "ref": base_pay.id, "name": "BASE_PAY"},
        "right": {"node": "parameter", "ref": rate.trace_id, "name": "P_RATE"},
    }
    assert net.status == "auto"
    assert net.expression is not None
    assert net.expression["left"] == {
        "node": "column",
        "ref": derived["CF_GROSS"].id,
        "name": "CF_GROSS",
    }


def test_unresolved_ambiguous_and_dependent_references_are_manual(tmp_path: Path) -> None:
    def unit(name: str, expression: str) -> str:
        return (
            f'<function name="{name}"><textSource>function {name} return number is '
            f"begin return {expression}; end;</textSource></function>"
        )

    units = "".join(
        unit(name, expression)
        for name, expression in (
            ("CF_MISSING", ":NOT_DECLARED + 1"),
            ("CF_AMBIGUOUS", ":DUP + 1"),
            ("CF_SHARED", ":P_SHARED"),
            ("CF_PLACEHOLDER", ":CP_NOTE"),
            ("CF_TRANSITIVE", ":CF_PLACEHOLDER * 2"),
            ("CF_A", ":CF_B + 1"),
            ("CF_B", ":CF_A + 1"),
            ("CF_SELF", ":CF_SELF + 1"),
        )
    )
    formulas = "".join(
        f'<formula name="{name}" source="{name}"/>'
        for name in (
            "CF_MISSING",
            "CF_AMBIGUOUS",
            "CF_SHARED",
            "CF_PLACEHOLDER",
            "CF_TRANSITIVE",
            "CF_A",
            "CF_B",
            "CF_SELF",
        )
    )
    crd = _crd_from_xml(
        tmp_path,
        f"""<report name="SYNTHETIC">
  <data>
    <dataSource name="Q_ONE"><select>SELECT 1 AS dup FROM dual</select>
      <group name="G_ONE">
        <dataItem name="DUP"/><dataItem name="P_SHARED"/><placeholder name="CP_NOTE"/>
        {formulas}
      </group>
    </dataSource>
    <dataSource name="Q_TWO"><select>SELECT 1 AS dup FROM dual</select>
      <group name="G_TWO"><dataItem name="dup"/></group>
    </dataSource>
    <parameter name="p_shared"/>
  </data>
  <programUnits>{units}</programUnits>
</report>""",
    )
    derived = _derived(crd)
    expected = {
        "CF_MISSING": "FORMULA_REFERENCE_UNRESOLVED",
        "CF_AMBIGUOUS": "FORMULA_REFERENCE_AMBIGUOUS",
        "CF_SHARED": "FORMULA_REFERENCE_AMBIGUOUS",
        "CF_PLACEHOLDER": "FORMULA_DEPENDENCY_NOT_AUTO",
        "CF_TRANSITIVE": "FORMULA_DEPENDENCY_NOT_AUTO",
        "CF_A": "FORMULA_DEPENDENCY_CYCLE",
        "CF_B": "FORMULA_DEPENDENCY_CYCLE",
        "CF_SELF": "FORMULA_DEPENDENCY_CYCLE",
    }

    assert {name: _translation(derived[name]) for name in expected} == {
        name: ("manual", reason) for name, reason in expected.items()
    }
    assert all(derived[name].translation.expression is None for name in expected)  # type: ignore[union-attr]
    findings = {(item.code, item.trace_id) for item in crd.findings}
    assert all((reason, derived[name].id) in findings for name, reason in expected.items())
    duplicate_dup = next(item for item in crd.data_model.data_items if item.name == "dup")
    shared_parameter = crd.parameters[0]
    assert ("DUPLICATE_COLUMN_NAME", duplicate_dup.id) in findings
    assert ("DUPLICATE_PARAMETER_NAME", shared_parameter.trace_id) in findings
    _assert_feature_codes_agree_with_statuses(crd)


def test_summary_and_link_references_resolve_with_explicit_status_rules(
    tmp_path: Path,
) -> None:
    crd = _crd_from_xml(
        tmp_path,
        """<report name="SYNTHETIC">
  <data>
    <dataSource name="Q_PARENT"><select>SELECT 1 AS parent_id, 2 AS amount FROM dual</select>
      <group name="G_PARENT">
        <dataItem name="PARENT_ID"/><dataItem name="AMOUNT"/><placeholder name="CP_MANUAL"/>
        <summary name="CS_GROUP" source="amount" function="sum" reset="g_parent"/>
        <summary name="CS_REPORT" source="AMOUNT" function="count" reset="report"/>
        <summary name="CS_PAGE" source="AMOUNT" function="sum" reset="page"/>
        <summary name="CS_PERCENT" source="AMOUNT" function="percentOfTotal" reset="report"/>
        <summary name="CS_UNKNOWN" source="AMOUNT" function="median" reset="report"/>
        <summary name="CS_NO_SOURCE" function="sum" reset="report"/>
        <summary name="CS_BAD_SOURCE" source="NOT_DECLARED" function="sum" reset="report"/>
        <summary name="CS_BAD_RESET" source="AMOUNT" function="sum" reset="G_NOT_DECLARED"/>
        <summary name="CS_OF_PLACEHOLDER" source="CP_MANUAL" function="sum" reset="report"/>
      </group>
    </dataSource>
    <dataSource name="Q_CHILD"><select>SELECT 3 AS child_id FROM dual</select>
      <group name="G_CHILD"><dataItem name="CHILD_ID"/></group>
    </dataSource>
    <link name="L_GOOD" parentGroup="G_PARENT" parentColumn="PARENT_ID"
          childQuery="Q_CHILD" childColumn="CHILD_ID"/>
    <link name="L_WRONG_QUERY" parentGroup="G_PARENT" parentColumn="CHILD_ID"
          childQuery="Q_CHILD" childColumn="PARENT_ID"/>
    <link name="L_MISSING" parentGroup="G_MISSING" childQuery="Q_MISSING"/>
  </data>
</report>""",
    )
    derived = _derived(crd)
    items = {item.name: item for item in crd.data_model.data_items}
    groups = {group.name: group for group in crd.data_model.groups}
    queries = {query.name: query for query in crd.data_model.queries}
    links = {link.name: link for link in crd.data_model.links}

    assert (derived["CS_GROUP"].source_ref, derived["CS_GROUP"].reset_ref) == (
        items["AMOUNT"].id,
        groups["G_PARENT"].id,
    )
    assert derived["CS_REPORT"].reset_ref == "report"
    assert derived["CS_PAGE"].reset_ref == "page"
    assert {name: _translation(column) for name, column in derived.items()} == {
        "CP_MANUAL": ("manual", "PLACEHOLDER_REQUIRES_REDEVELOPMENT"),
        "CS_GROUP": ("auto", None),
        "CS_REPORT": ("auto", None),
        "CS_PAGE": ("manual", "SUMMARY_PAGE_RESET_UNSUPPORTED"),
        "CS_PERCENT": ("manual", "SUMMARY_PERCENT_OF_TOTAL_UNSUPPORTED"),
        "CS_UNKNOWN": ("unsupported", "UNKNOWN_SUMMARY_FUNCTION"),
        "CS_NO_SOURCE": ("manual", "SUMMARY_SOURCE_UNRESOLVED"),
        "CS_BAD_SOURCE": ("manual", "SUMMARY_SOURCE_UNRESOLVED"),
        "CS_BAD_RESET": ("manual", "SUMMARY_RESET_UNRESOLVED"),
        "CS_OF_PLACEHOLDER": ("manual", "SUMMARY_DEPENDENCY_NOT_AUTO"),
    }
    assert derived["CS_UNKNOWN"].function == "median"
    assert derived["CS_UNKNOWN"].translation is not None
    assert derived["CS_UNKNOWN"].translation.rule_id is None
    page_feature = next(item for item in crd.features if item.code == "ORA_SUMMARY_PAGE_RESET")
    assert (page_feature.status, page_feature.reason_code) == (
        "manual",
        "SUMMARY_PAGE_RESET_UNSUPPORTED",
    )
    assert links["L_GOOD"].model_dump(
        include={"parent_group", "parent_column", "child_query", "child_column"}
    ) == {
        "parent_group": groups["G_PARENT"].id,
        "parent_column": items["PARENT_ID"].id,
        "child_query": queries["Q_CHILD"].id,
        "child_column": items["CHILD_ID"].id,
    }
    assert links["L_WRONG_QUERY"].parent_column is None
    assert links["L_WRONG_QUERY"].child_column is None
    assert links["L_WRONG_QUERY"].source_attributes["parentColumn"] == "CHILD_ID"
    assert (links["L_MISSING"].parent_group, links["L_MISSING"].child_query) == (None, None)
    link_findings = sorted(
        (item.trace_id.rsplit("/", 1)[-1], item.code)
        for item in crd.findings
        if item.code.startswith("DATA_LINK_") and item.trace_id is not None
    )
    assert link_findings == [
        ("L_MISSING", "DATA_LINK_CHILD_QUERY_UNRESOLVED"),
        ("L_MISSING", "DATA_LINK_PARENT_GROUP_UNRESOLVED"),
        ("L_WRONG_QUERY", "DATA_LINK_CHILD_COLUMN_UNRESOLVED"),
        ("L_WRONG_QUERY", "DATA_LINK_PARENT_COLUMN_UNRESOLVED"),
    ]
    _assert_feature_codes_agree_with_statuses(crd)


def test_query_binds_resolve_to_parameters_and_columns_with_findings(tmp_path: Path) -> None:
    crd = _crd_from_xml(
        tmp_path,
        """<report name="SYNTHETIC">
  <data>
    <dataSource name="Q_ORDERS" defaultGroupName="G_ORDERS">
      <select><![CDATA[
        SELECT order_id, order_status FROM synthetic.synthetic_orders
        WHERE order_status = :p_status -- :P_IN_COMMENT
          AND order_id > :P_MISSING
      ]]></select>
      <group name="G_ORDERS">
        <dataItem name="ORDER_ID"/><dataItem name="ORDER_STATUS"/>
      </group>
    </dataSource>
    <dataSource name="Q_LINES" defaultGroupName="G_LINES">
      <select><![CDATA[
        SELECT order_id AS order_id1, line_number, amount FROM synthetic.synthetic_order_lines
        WHERE order_id = :ORDER_ID AND amount > :CF_THRESHOLD
          AND line_number <> :LINE_NUMBER AND line_number < :P_DUPLICATE
      ]]></select>
      <group name="G_LINES">
        <dataItem name="ORDER_ID1"/><dataItem name="LINE_NUMBER"/><dataItem name="AMOUNT"/>
      </group>
    </dataSource>
    <link name="L_ORDERS_LINES" parentGroup="G_ORDERS" childQuery="Q_LINES"/>
    <formula name="CF_THRESHOLD" datatype="number"/>
    <parameter name="P_STATUS" datatype="character">
      <listOfValues>
        <selectStatement><![CDATA[
          SELECT status_name FROM synthetic.synthetic_statuses
          WHERE status_name <> q'[it's :P_IN_LITERAL]' AND status_name <> :ORDER_STATUS
            AND status_name LIKE :P_REGION || '%'
        ]]></selectStatement>
      </listOfValues>
    </parameter>
    <userParameter name="P_REGION" datatype="character"/>
    <parameter name="P_DUPLICATE" datatype="number"/>
    <userParameter name="P_DUPLICATE" datatype="number"/>
  </data>
</report>""",
    )
    queries = {query.name: query for query in crd.data_model.queries}
    items = {item.name: item for item in crd.data_model.data_items}
    parameters = {parameter.name: parameter for parameter in crd.parameters}
    threshold = _derived(crd)["CF_THRESHOLD"]
    orders, lines, lov = (queries[name] for name in ("Q_ORDERS", "Q_LINES", "P_STATUS_LOV"))

    assert orders.bind_references == [
        QueryBindReference(name="P_MISSING", status="unresolved"),
        QueryBindReference(
            name="P_STATUS",
            kind="parameter",
            ref=parameters["P_STATUS"].trace_id,
            status="resolved",
        ),
    ]
    assert lines.bind_references == [
        QueryBindReference(name="CF_THRESHOLD", kind="column", ref=threshold.id, status="resolved"),
        QueryBindReference(
            name="LINE_NUMBER",
            kind="column",
            ref=items["LINE_NUMBER"].id,
            query_ref=lines.id,
            status="resolved",
        ),
        QueryBindReference(
            name="ORDER_ID",
            kind="column",
            ref=items["ORDER_ID"].id,
            query_ref=orders.id,
            status="resolved",
        ),
        QueryBindReference(name="P_DUPLICATE", status="ambiguous"),
    ]
    assert lov.bind_references == [
        QueryBindReference(
            name="ORDER_STATUS",
            kind="column",
            ref=items["ORDER_STATUS"].id,
            query_ref=orders.id,
            status="resolved",
        ),
        QueryBindReference(
            name="P_REGION",
            kind="parameter",
            ref=parameters["P_REGION"].trace_id,
            status="resolved",
        ),
    ]
    assert sorted(
        (item.code, item.trace_id) for item in crd.findings if item.code.startswith("QUERY_BIND_")
    ) == sorted(
        [
            ("QUERY_BIND_UNRESOLVED", orders.id),
            ("QUERY_BIND_COLUMN_REFERENCE", lines.id),
            ("QUERY_BIND_SAME_QUERY_COLUMN", lines.id),
            ("QUERY_BIND_COLUMN_REFERENCE", lines.id),
            ("QUERY_BIND_AMBIGUOUS", lines.id),
            ("QUERY_BIND_COLUMN_REFERENCE", lov.id),
        ]
    )
    # The census counts a bind as a column reference exactly when the CRD
    # resolves it to a column, and each feature traces to the query holding it.
    bind_features = sorted(
        (item.code, item.trace_id) for item in crd.features if item.code.startswith("ORA_BIND_")
    )
    assert bind_features == sorted(
        ("ORA_BIND_COLUMN_REFERENCE" if bind.kind == "column" else "ORA_BIND_PARAMETER", query.id)
        for query in (orders, lines, lov)
        for bind in query.bind_references
    )


def test_census_and_crd_classify_program_unit_formulas_consistently(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-consistency.xml"
    source.write_text(
        """<report name="SYNTHETIC">
  <data>
    <dataSource name="Q_PAY"><select>SELECT 1 AS base_pay, 2 AS bonus_pay FROM dual</select>
      <group name="G_PAY">
        <dataItem name="BASE_PAY"/><dataItem name="BONUS_PAY"/>
        <formula name="CF_TOTAL_PAY" source="cf_total_payformula" datatype="number"/>
        <formula name="CF_UNRESOLVED" source="CF_UNRESOLVED"/>
        <formula name="CF_DECLARED" source="CF_DECLARED"/>
        <summary name="CS_TOTAL" source="CF_TOTAL_PAY" function="sum" reset="report"/>
        <summary name="CS_PAGE" source="BASE_PAY" function="sum" reset="page"/>
      </group>
    </dataSource>
  </data>
  <programUnits>
    <function name="CF_TOTAL_PAYFORMULA" returnType="number"><textSource><![CDATA[
      function CF_TOTAL_PAYFormula return Number is
      begin
        return (:base_pay + nvl(:bonus_pay,0));
      end;
    ]]></textSource></function>
    <function name="CF_UNRESOLVED"><textSource>function CF_UNRESOLVED return number is
      begin return :NOT_DECLARED + 1; end;</textSource></function>
    <function name="CF_DECLARED"><textSource>function CF_DECLARED return number is
      v_rate number := 2; begin return :BASE_PAY * v_rate; end;</textSource></function>
  </programUnits>
</report>""",
        encoding="utf-8",
    )
    census = census_xml(source, DiscoveryConfig())
    crd = build_crd(
        report_id="RPT-0099",
        source_relative_path="oracle-reports/synthetic-consistency.xml",
        source_format="xml",
        source_hash=hashlib.sha256(source.read_bytes()).hexdigest(),
        census=census,
        catalogue=build_catalogue(ROOT / "examples" / "database-schema"),
    )
    classified = {
        (item.code, item.trace_id.rsplit("/", 1)[-1]): (item.status, item.reason_code)
        for item in crd.features
        if item.code.startswith(("ORA_FORMULA_", "ORA_SUMMARY_"))
        and item.code not in {"ORA_FORMULA_COLUMN", "ORA_SUMMARY_COLUMN"}
    }

    assert census.features["ORA_FORMULA_SIMPLE"] == 2
    assert census.features["ORA_FORMULA_COMPLEX"] == 1
    assert census.features["ORA_SUMMARY_REGULAR"] == 1
    assert census.features["ORA_SUMMARY_PAGE_RESET"] == 1
    assert classified == {
        ("ORA_FORMULA_SIMPLE", "CF_TOTAL_PAY"): ("auto", None),
        ("ORA_FORMULA_SIMPLE", "CF_UNRESOLVED"): ("manual", "FORMULA_REFERENCE_UNRESOLVED"),
        ("ORA_FORMULA_COMPLEX", "CF_DECLARED"): ("manual", "FORMULA_DECLARATIONS_UNSUPPORTED"),
        ("ORA_SUMMARY_REGULAR", "CS_TOTAL"): ("auto", None),
        ("ORA_SUMMARY_PAGE_RESET", "CS_PAGE"): ("manual", "SUMMARY_PAGE_RESET_UNSUPPORTED"),
    }
    _assert_feature_codes_agree_with_statuses(crd)


def test_crd_preserves_xml_comments_as_unmodelled_source(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-comment.xml"
    source.write_text(
        '<report name="SYNTHETIC"><!-- preserve this note --><data/></report>',
        encoding="utf-8",
    )
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    crd = build_crd(
        report_id="RPT-0007",
        source_relative_path="oracle-reports/synthetic-comment.xml",
        source_format="xml",
        source_hash=source_hash,
        census=census_xml(source, DiscoveryConfig()),
        catalogue=build_catalogue(ROOT / "examples" / "database-schema"),
    )

    assert any("<!-- preserve this note -->" in item.xml for item in crd.unknown_elements)


def test_invalid_page_values_remain_source_data_with_a_finding(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-page.xml"
    source.write_text(
        '<report name="SYNTHETIC"><paperLayout width="not-a-number" '
        'height="11" unit="in" orientation="diagonal"/></report>',
        encoding="utf-8",
    )
    crd = build_crd(
        report_id="RPT-0007",
        source_relative_path="oracle-reports/synthetic-page.xml",
        source_format="xml",
        source_hash=hashlib.sha256(source.read_bytes()).hexdigest(),
        census=census_xml(source, DiscoveryConfig()),
        catalogue=build_catalogue(ROOT / "examples" / "database-schema"),
    )

    assert crd.report.page.width is None
    assert crd.report.page.source_attributes["width"] == "not-a-number"
    assert {"PAGE_VALUE_UNPARSED", "PAGE_ORIENTATION_UNSUPPORTED"} <= {
        finding.code for finding in crd.findings
    }


def test_lexical_placeholder_does_not_hide_a_real_column() -> None:
    _, columns, _, _ = _select_aliases(
        "SELECT ORA2PBI_LEXICAL_PARAMETER FROM synthetic.orders "
        "WHERE order_id = &P_FILTER"
    )

    assert columns == ["ORA2PBI_LEXICAL_PARAMETER", "ORDER_ID"]


@pytest.mark.parametrize(
    ("source", "expected_status", "expected_code"),
    [
        ("return :A * 2 + 1;", "auto", "F-ARITHMETIC"),
        ("return NVL(:A, 0);", "auto", "F-NVL"),
        ("return DECODE(:STATUS, 'OPEN', 1, 0);", "auto", "F-DECODE"),
        ("if :A > 100 then return :A; else return 0; end if;", "auto", "F-CASE"),
        ("return CASE WHEN :A > 100 THEN :A ELSE 0 END;", "auto", "F-CASE"),
        ("return TO_CHAR(SYSDATE, 'YYYY-MM-DD');", "auto", "F-TO-CHAR"),
        ("return TO_CHAR(:A, 'FM999G999G999D00');", "auto", "F-TO-CHAR"),
        (
            "function CF_TOTAL_PAYFormula return Number is\nbegin\n"
            "  return (:base_pay + nvl(:bonus_pay,0));\nend;",
            "auto",
            "F-NVL",
        ),
        ("return (:A + 1) * 2;", "auto", "F-ARITHMETIC"),
        ("return(:A + 1);", "auto", "F-ARITHMETIC"),
        ("if :A > 0 then return :A; end if; return 0;", "auto", "F-CASE"),
        ("return :A + 1; -- select 1 from dual", "auto", "F-ARITHMETIC"),
        ("return :A /* update later */ + 1;", "auto", "F-ARITHMETIC"),
        ("return DECODE(:STATUS, 'UPDATE', 1, 0);", "auto", "F-DECODE"),
        ("return 'N;A';", "auto", "F-ARITHMETIC"),
        (
            "return TO_CHAR(SYSDATE, 'unsupported-mask');",
            "manual",
            "FORMULA_EXPRESSION_UNSUPPORTED",
        ),
        ("return 'unterminated;", "manual", "FORMULA_EXPRESSION_UNSUPPORTED"),
        ("return :A || 'text';", "manual", "FORMULA_EXPRESSION_UNSUPPORTED"),
        (
            "begin execute immediate 'danger'; return 1; end;",
            "unsupported",
            "FORMULA_SIDE_EFFECT_OR_SQL",
        ),
        ("return :A + (select 1 from dual);", "unsupported", "FORMULA_SIDE_EFFECT_OR_SQL"),
        (
            "function CF_X return number is v_rate number := get_rate(:A); "
            "begin return :A * v_rate; end;",
            "manual",
            "FORMULA_DECLARATIONS_UNSUPPORTED",
        ),
        ("return :A * pkg_rates.c_vat;", "manual", "FORMULA_IDENTIFIER_UNSUPPORTED"),
        ("return USER;", "manual", "FORMULA_IDENTIFIER_UNSUPPORTED"),
        ("return :A * v_rate;", "manual", "FORMULA_IDENTIFIER_UNSUPPORTED"),
        ("if :A > 0 then return :A; end if;", "manual", "FORMULA_IF_WITHOUT_ELSE"),
        (
            "function CF_X return number is begin if :A > 0 then return :A; end if; end;",
            "manual",
            "FORMULA_IF_WITHOUT_ELSE",
        ),
        (
            "if :A > 0 then return 1; elsif :A < 0 then return -1; else return 0; end if;",
            "manual",
            "FORMULA_CONTROL_FLOW_UNSUPPORTED",
        ),
        ("return :NOT_DECLARED + 1;", "manual", "FORMULA_REFERENCE_UNRESOLVED"),
    ],
)
def test_formula_subset_has_explicit_acceptance_and_rejection(
    source: str, expected_status: str, expected_code: str
) -> None:
    result = analyse_formula(source, _resolve_synthetic)

    assert result.status == expected_status
    if expected_status == "auto":
        assert (result.rule_id, result.reason_code) == (expected_code, None)
        assert result.expression is not None
        assert '"node": "bind"' not in json.dumps(result.expression)
    else:
        assert (result.rule_id, result.reason_code) == (None, expected_code)
        assert result.expression is None


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("return " + "decode(" * 16 + ":A" + ",1,2,3,4,5)" * 16 + ";", "FORMULA_TOO_COMPLEX"),
        ("return " + "+".join([":A"] * 400) + ";", "FORMULA_TOO_COMPLEX"),
        ("return :A /*" + "x" * 5_000 + "*/; x := 1;", "FORMULA_CONTROL_FLOW_UNSUPPORTED"),
        ("if :A" + " " * 5_000 + "= 1 then x := 1;", "FORMULA_CONTROL_FLOW_UNSUPPORTED"),
        (
            "return to_char(:A, 'DD-MON-YYYY', 'NLS_DATE_LANGUAGE=FRENCH');",
            "FORMULA_EXPRESSION_UNSUPPORTED",
        ),
    ],
)
def test_costly_or_partly_understood_formulas_are_left_manual_quickly(
    source: str, reason: str
) -> None:
    started = time.perf_counter()

    result = analyse_formula(source, _resolve_synthetic)

    assert (result.status, result.reason_code) == ("manual", reason)
    # Before the limits, each of the slow cases took far longer than this.
    assert time.perf_counter() - started < 5


def test_empty_strings_are_null_as_in_oracle() -> None:
    result = analyse_formula("return nvl(:A, '');", _resolve_synthetic)

    assert result.expression is not None
    assert result.expression["arguments"][1] == {
        "node": "literal",
        "valueType": "null",
        "value": None,
    }


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (":D2 - :D1", "FORMULA_DATE_ARITHMETIC_UNSUPPORTED"),
        ("nvl(:D1, sysdate) + 30", "FORMULA_DATE_ARITHMETIC_UNSUPPORTED"),
        ("sysdate - 1", "FORMULA_DATE_ARITHMETIC_UNSUPPORTED"),
        ("nvl(:D1, :D2)", None),
        (":N - 1", None),
    ],
)
def test_date_arithmetic_is_manual_because_oracle_counts_in_days(
    tmp_path: Path, body: str, reason: str | None
) -> None:
    crd = _crd_from_xml(
        tmp_path,
        f"""<report name="SYNTHETIC"><data><dataSource name="Q_1">
        <select>select d1, d2, n from synthetic.t</select>
        <group name="G_1"><dataItem name="D1" datatype="date"/>
        <dataItem name="D2" oracleDatatype="date"/><dataItem name="N" datatype="number"/>
        <formula name="CF_X" datatype="number"><textSource>
        begin return {body}; end;</textSource></formula></group></dataSource></data></report>""",
    )

    assert _translation(_derived(crd)["CF_X"]) == ("manual" if reason else "auto", reason)


def test_parentheses_are_encoded_by_the_expression_tree() -> None:
    result = analyse_formula("return (:A + 1) * 2;", _resolve_synthetic)
    column = {"node": "column", "ref": "RPT-0099:G/A", "name": "A"}

    assert result.expression == {
        "node": "binary",
        "operator": "multiply",
        "left": {
            "node": "binary",
            "operator": "add",
            "left": column,
            "right": {"node": "literal", "valueType": "number", "value": "1"},
        },
        "right": {"node": "literal", "valueType": "number", "value": "2"},
    }


def test_final_return_becomes_the_else_branch() -> None:
    result = analyse_formula("if :A > 0 then return :A; end if; return 0;", _resolve_synthetic)

    assert result.expression is not None
    assert result.expression["else"] == {"node": "literal", "valueType": "number", "value": "0"}


@pytest.mark.parametrize(
    ("source", "name"),
    [
        ("return SYSDATE;", "sysdate"),
        ("return CURRENT_DATE;", "currentDate"),
        ("return SYSTIMESTAMP;", "systemTimestamp"),
    ],
)
def test_oracle_system_values_remain_system_value_nodes(source: str, name: str) -> None:
    assert analyse_formula(source, _resolve_synthetic).expression == {
        "node": "systemValue",
        "name": name,
    }


def test_discovery_writes_and_refreshes_only_current_crds(tmp_path: Path) -> None:
    workspace = tmp_path / "synthetic-workspace"
    report_dir = workspace / "input" / "oracle-reports"
    report_dir.mkdir(parents=True)
    shutil.copyfile(FIXTURE, report_dir / FIXTURE.name)
    shutil.copytree(
        ROOT / "examples" / "database-schema",
        workspace / "input" / "database-schema",
    )
    input_root = workspace / "input"
    output_root = workspace / "output"

    first = discover(input_root, output_root, DiscoveryConfig())
    summary = first["business_logic"][0]
    report_id = summary["report_id"]
    assert "components" not in summary
    assert summary["feature_counts"]["ORA_FORMULA_SIMPLE"] == {"auto": 5}
    crd_path = output_root / "ir" / f"{report_id}.crd.json"
    initial = load_crd(crd_path)
    assert initial.report.source.sha256 == hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    assert sum(sum(counts.values()) for counts in summary["feature_counts"].values()) == len(
        initial.features
    )
    assert first["report_names"][report_id] == FIXTURE.stem
    migration_report = (
        output_root / "migration-reports" / f"migration-{FIXTURE.stem}.md"
    ).read_text(encoding="utf-8")
    assert migration_report.startswith(f"# Migration report \u2014 {FIXTURE.stem}")
    assert report_id not in migration_report
    assert "<!-- PHASE:BUSINESS_LOGIC -->" in migration_report
    assert "| ORA_FORMULA_COLUMN |" in migration_report

    detail = discover(input_root, output_root, DiscoveryConfig(), report_ids=[report_id])
    components = detail["business_logic"][0]["components"]
    assert [item["component_ref"] for item in components[:2]] == [
        f"{report_id}:C0001",
        f"{report_id}:C0002",
    ]
    assert [item["trace_id"] for item in components] == [
        feature.trace_id for feature in initial.features
    ][:100]
    assert len(components) + detail["business_logic"][0]["omitted_components"] == len(
        initial.features
    )

    unchanged = discover(
        input_root,
        output_root,
        DiscoveryConfig(),
        report_ids=[report_id],
        changed_only=True,
    )
    assert unchanged["business_logic"] == []
    assert load_crd(crd_path) == initial

    source = report_dir / FIXTURE.name
    source.write_text(
        source.read_text(encoding="utf-8").replace(
            "SYNTHETIC_PHASE4", "SYNTHETIC_PHASE4_CHANGED"
        ),
        encoding="utf-8",
    )
    discover(
        input_root,
        output_root,
        DiscoveryConfig(),
        report_ids=[report_id],
        changed_only=True,
    )
    refreshed = load_crd(crd_path)
    assert refreshed.report.source.sha256 != initial.report.source.sha256

    source.write_text("<report>", encoding="utf-8")
    discover(input_root, output_root, DiscoveryConfig(), report_ids=[report_id])
    assert not crd_path.exists()
    migration_report = (
        output_root / "migration-reports" / f"migration-{FIXTURE.stem}.md"
    ).read_text(encoding="utf-8")
    assert "Not available: current XML was not parsed successfully." in migration_report
    assert "| ORA_FORMULA_COLUMN |" not in migration_report


_SENSITIVE_REPORT = """<report name="SYNTHETIC_PAYROLL_SECRET">
  <data>
    <dataSource name="Q_PAYROLL_SECRET">
      <select><![CDATA[
        SELECT amount AS bonus_base_secret FROM synthetic.synthetic_orders
      ]]></select>
      <group name="G_PAYROLL_SECRET">
        <dataItem name="BONUS_BASE_SECRET" datatype="number"/>
        <formula name="CF_BONUS_SECRET" source="CF_BONUS_SECRET" datatype="number"/>
      </group>
    </dataSource>
  </data>
  <programUnits>
    <function name="CF_BONUS_SECRET"><textSource><![CDATA[
      function CF_BONUS_SECRET return number is begin return :BONUS_BASE_SECRET * 2; end;
    ]]></textSource></function>
  </programUnits>
</report>
"""


def test_agent_output_includes_crd_trace_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ora2pbi.cli as cli

    repository = tmp_path / "repository"
    (repository / "config").mkdir(parents=True)
    (repository / "config" / "migration.yaml").write_text(
        "version: 1\ndatabase:\n  strategy: oracle-retained\ntargets:\n  default: paginated\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    reports = workspace / "input" / "oracle-reports"
    reports.mkdir(parents=True)
    (reports / "synthetic-payroll.xml").write_text(_SENSITIVE_REPORT, encoding="utf-8")
    monkeypatch.setattr(cli, "_repository_root", lambda: repository)
    monkeypatch.setattr(cli, "verify_repository", lambda _root: SimpleNamespace(passed=True))

    result = CliRunner().invoke(
        cli.app,
        ["discover", "--workspace", str(workspace), "--format", "agent", "--reports", "RPT-0001"],
    )

    assert result.exit_code == 0, result.output
    detail = json.loads(result.stdout)["business_logic"][0]
    assert any(
        component.get("trace_id", "").endswith("/CF_BONUS_SECRET")
        for component in detail["components"]
    )
