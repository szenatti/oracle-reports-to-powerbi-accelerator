from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from ora2pbi.discovery.config import DiscoveryConfig, DiscoveryOverride
from ora2pbi.discovery.outputs import extraction_plan, write_rwconverter_scripts
from ora2pbi.discovery.scanner import ScannedFile, near_duplicate_pairs, scan_input

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


def test_scanner_classifies_and_hashes_synthetic_inputs(tmp_path: Path) -> None:
    source = tmp_path / "input"
    source.mkdir()
    (source / "sample.xml").write_text(
        '<report name="SYNTHETIC"><data/></report>', encoding="utf-8"
    )
    (source / "sample.rdf").write_bytes(b"synthetic-rdf-placeholder")
    (source / "sample.rep").write_bytes(b"synthetic-rep-placeholder")

    files = {item.relative_path: item for item in scan_input(source, DiscoveryConfig())}

    assert files["sample.xml"].file_type == "oracle-reports-xml"
    assert files["sample.xml"].sha256 is not None
    assert files["sample.rdf"].status == "needs_extraction"
    assert files["sample.rdf"].sha256 is not None
    assert files["sample.rep"].status == "inventory_only"


def test_xml_census_enforces_size_and_depth_limits(tmp_path: Path) -> None:
    from ora2pbi.discovery.xml_census import XMLCensusError, census_xml

    oversized = tmp_path / "synthetic-oversized.xml"
    oversized.write_text("<report>" + ("x" * 1024) + "</report>", encoding="utf-8")
    with pytest.raises(XMLCensusError) as size_error:
        census_xml(oversized, DiscoveryConfig(max_xml_bytes=1024))
    assert size_error.value.code == "XML_SIZE_LIMIT"

    deep = tmp_path / "synthetic-deep.xml"
    levels = 9
    deep.write_text(
        "<report>" + "<unknown>" * levels + "</unknown>" * levels + "</report>",
        encoding="utf-8",
    )
    with pytest.raises(XMLCensusError) as depth_error:
        census_xml(deep, DiscoveryConfig(max_xml_depth=8))
    assert depth_error.value.code == "XML_DEPTH_LIMIT"


def test_scanner_detects_near_duplicate_xml_with_configured_threshold() -> None:
    content = b"<report>" + (b"synthetic-content " * 40) + b"</report>"
    changed = content.replace(b"synthetic-content", b"synthetic-contentx", 1)
    files = [
        ScannedFile(
            relative_path=f"oracle-reports/{name}.xml",
            extension=".xml",
            size_bytes=len(value),
            sha256=digest * 64,
            file_type="oracle-reports-xml",
            status="discovered",
            content=value,
        )
        for name, value, digest in (
            ("primary", content, "a"),
            ("near-copy", changed, "b"),
        )
    ]

    assert near_duplicate_pairs(files, DiscoveryConfig()) == [
        ("oracle-reports/near-copy.xml", "oracle-reports/primary.xml")
    ]
    assert (
        near_duplicate_pairs(
            files,
            DiscoveryConfig(near_duplicate_threshold=1.0),
        )
        == []
    )


def test_near_duplicate_detection_scales_for_large_synthetic_files(
    tmp_path: Path,
) -> None:
    shared_tokens = [f"field{index:05d}" for index in range(19_000)]
    near_copy_tokens = list(shared_tokens)
    near_copy_tokens[9_500] = "changed_field"
    for index in range(50):
        if index == 0:
            tokens = shared_tokens
        elif index == 1:
            tokens = near_copy_tokens
        else:
            tokens = [f"unique{index:02d}_{token}" for token in shared_tokens]
        content = f"<report> {' '.join(tokens)} </report>".encode()
        assert len(content) >= 200_000
        (tmp_path / f"report-{index:02d}.xml").write_bytes(content)

    script = """
import json
import sys
from pathlib import Path
from ora2pbi.discovery.config import DiscoveryConfig
from ora2pbi.discovery.scanner import ScannedFile, near_duplicate_pairs

records = []
for index, path in enumerate(sorted(Path(sys.argv[1]).glob("*.xml"))):
    content = path.read_bytes()
    records.append(ScannedFile(
        relative_path=f"synthetic/{path.name}",
        extension=".xml",
        size_bytes=len(content),
        sha256=f"{index:064x}",
        file_type="oracle-reports-xml",
        status="discovered",
        content=content,
    ))
print(json.dumps(near_duplicate_pairs(records, DiscoveryConfig())))
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        check=True,
        capture_output=True,
        cwd=ROOT,
        text=True,
        timeout=30,
    )

    assert json.loads(result.stdout) == [["synthetic/report-00.xml", "synthetic/report-01.xml"]]


def test_extraction_scripts_use_explicit_sources_and_no_credentials(
    tmp_path: Path,
) -> None:
    files = [
        ScannedFile(
            relative_path="oracle-reports/café report.rdf",
            extension=".rdf",
            size_bytes=12,
            sha256="0" * 64,
            file_type="oracle-reports-rdf",
            status="needs_extraction",
        )
    ]

    output_root = tmp_path / "output"
    assert (
        write_rwconverter_scripts(
            files,
            output_root,
            input_root=tmp_path / "input",
        )
        == 1
    )
    bash = (output_root / "extraction" / "rwconverter.sh").read_text(encoding="utf-8")
    powershell_path = output_root / "extraction" / "rwconverter.ps1"
    powershell = powershell_path.read_text(encoding="utf-8-sig")
    bash_path = tmp_path / "output" / "extraction" / "rwconverter.sh"

    assert "BATCH=YES" in bash and "BATCH=YES" in powershell
    assert "SOURCE=$source_path" in bash
    assert "SOURCE=" in powershell
    assert "café report.rdf" in bash and "café report.rdf" in powershell
    assert "ORA2PBI_RWCONVERTER" in bash and "ORA2PBI_RWCONVERTER" in powershell
    assert "rwconverter.sh" in bash
    assert "rwconverter.bat" in powershell and "rwconverter.exe" in powershell
    assert powershell.index("rwconverter.bat") < powershell.index("rwconverter.exe")
    assert powershell.index("rwconverter.exe") < powershell.index("'rwconverter'")
    assert powershell_path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert "AUTHID" not in bash + powershell
    assert "PASSWORD" not in bash.upper() + powershell.upper()
    assert "SOURCE=*" not in bash
    bash_executable = shutil.which("bash")
    if bash_executable:
        subprocess.run([bash_executable, "-n", str(bash_path)], check=True)


_POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")


def _extraction_workspace(tmp_path: Path, *names: str) -> Path:
    workspace = tmp_path / "workspace"
    (workspace / "input" / "oracle-reports").mkdir(parents=True)
    files = []
    for name in names or ("synthetic",):
        (workspace / "input" / "oracle-reports" / f"{name}.rdf").write_bytes(b"synthetic")
        files.append(
            ScannedFile(
                relative_path=f"oracle-reports/{name}.rdf",
                extension=".rdf",
                size_bytes=9,
                sha256="0" * 64,
                file_type="oracle-reports-rdf",
                status="needs_extraction",
            )
        )
    write_rwconverter_scripts(files, workspace / "output", input_root=workspace / "input")
    return workspace


def _run_extraction(workspace: Path, converter: Path) -> subprocess.CompletedProcess[str]:
    environment = {**os.environ, "ORA2PBI_RWCONVERTER": str(converter)}
    if sys.platform == "win32":
        command = [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(workspace / "output" / "extraction" / "rwconverter.ps1"),
        ]
    else:
        command = ["sh", str(workspace / "output" / "extraction" / "rwconverter.sh")]
    return subprocess.run(
        command, capture_output=True, text=True, env=environment, check=False, timeout=120
    )


def _shell_available() -> bool:
    return shutil.which("powershell" if sys.platform == "win32" else "sh") is not None


@pytest.mark.skipif(not _shell_available(), reason="needs PowerShell on Windows or sh elsewhere")
def test_extraction_fails_loudly_when_the_converter_writes_nothing(tmp_path: Path) -> None:
    workspace = _extraction_workspace(tmp_path)
    if sys.platform == "win32":
        converter = tmp_path / "fake.cmd"
        converter.write_text("@exit /b 0\r\n", encoding="ascii")
    else:
        converter = tmp_path / "fake.sh"
        converter.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        converter.chmod(0o755)

    result = _run_extraction(workspace, converter)

    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "FAILED input/oracle-reports/synthetic.rdf: no output file was written" in output
    assert "0 converted, 0 already extracted, 1 failed" in output


@pytest.mark.skipif(sys.platform != "win32", reason="Oracle's batch files exist only on Windows")
@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("set DOMAIN_HOME=$$domain_home$$\r\n", "unconfigured template"),
        ("start %ORACLE_HOME%\\bin\\rwconverter.exe %*\r\n", "starts the converter"),
    ],
)
def test_extraction_refuses_converters_that_report_false_success(
    tmp_path: Path, content: str, message: str
) -> None:
    workspace = _extraction_workspace(tmp_path)
    converter = tmp_path / "rwconverter.bat"
    converter.write_text("@echo off\r\n" + content, encoding="ascii")

    result = _run_extraction(workspace, converter)

    assert result.returncode != 0
    assert message in result.stdout + result.stderr


@pytest.mark.skipif(_POWERSHELL is None, reason="needs PowerShell")
def test_powershell_extraction_treats_curly_quotes_in_file_names_as_text(tmp_path: Path) -> None:
    names = (
        "Customer\u2019s invoice",
        "a\u2019 b c d;Write-Output INJECTED;#",
        "\u2018x\u201a\u201b",
    )
    workspace = _extraction_workspace(tmp_path, *names)
    converter = tmp_path / ("fake.cmd" if sys.platform == "win32" else "fake.sh")
    if sys.platform == "win32":
        converter.write_text("@exit /b 0\r\n", encoding="ascii")
    else:
        converter.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        converter.chmod(0o755)

    result = subprocess.run(
        [
            str(_POWERSHELL),
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(workspace / "output" / "extraction" / "rwconverter.ps1"),
        ],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "ORA2PBI_RWCONVERTER": str(converter)},
        check=False,
        timeout=120,
    )

    assert "0 converted, 0 already extracted, 3 failed" in result.stdout, result.stderr
    assert "INJECTED" not in [line.strip() for line in result.stdout.splitlines()]
    assert all((workspace / "input/oracle-reports" / f"{name}.rdf").is_file() for name in names)


def test_one_unusable_report_does_not_stop_discovery(tmp_path: Path) -> None:
    from ora2pbi.discovery.engine import discover

    reports = tmp_path / "input" / "oracle-reports"
    reports.mkdir(parents=True)
    shutil.copyfile(EXAMPLES / "oracle-reports" / "simple-tabular.xml", reports / "good.xml")
    layout = '<report name="SYNTHETIC"{}><layout><section name="main"><body>{}</body></section>'
    (reports / "deep.xml").write_text(
        layout.format("", '<frame name="M_PRIVATE">' * 120 + "</frame>" * 120)
        + "</layout></report>",
        encoding="utf-8",
    )
    (reports / "prefixed.xml").write_text(
        layout.format(' xmlns:o="urn:synthetic"', '<o:field name="F_A" source="A"/>')
        + "</layout></report>",
        encoding="utf-8",
    )

    result = discover(tmp_path / "input", tmp_path / "output", DiscoveryConfig())

    inventory = json.loads(
        (tmp_path / "output" / "inventory" / "inventory.json").read_text(encoding="utf-8")
    )
    by_name = {item["source_report_name"]: item for item in inventory["reports"]}
    findings = by_name["deep"]["findings"]
    assert result["status"] == "needs_attention" and result["counts"]["invalid_xml"] == 1
    assert by_name["good"]["status"] == by_name["prefixed"]["status"] == "discovered"
    assert by_name["deep"]["status"] == "invalid_xml"
    assert [item["code"] for item in findings] == ["REPORT_ANALYSIS_FAILED"]
    assert "M_PRIVATE" not in json.dumps(findings)


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="needs folder permissions that apply to the user"
)
def test_a_folder_that_cannot_be_read_needs_attention(tmp_path: Path) -> None:
    from ora2pbi.discovery.engine import discover
    from ora2pbi.summary import write_output_summary

    locked = tmp_path / "input" / "oracle-reports" / "locked"
    locked.mkdir(parents=True)
    locked.chmod(0o000)
    try:
        result = discover(tmp_path / "input", tmp_path / "output", DiscoveryConfig())
    finally:
        locked.chmod(0o755)

    summary = write_output_summary(tmp_path / "output").read_text(encoding="utf-8")
    assert result["status"] == "needs_attention"
    assert "`oracle-reports/locked`" in summary


def test_extraction_plan_orders_libraries_before_reports() -> None:
    files = [
        ScannedFile(
            relative_path=f"oracle-reports/{name}",
            extension=Path(name).suffix,
            size_bytes=1,
            sha256="0" * 64,
            file_type="synthetic",
            status="discovered",
        )
        for name in ("monthly.rdf", "shared.pll", "annual.rex", "z-library.pll")
    ]

    plan = extraction_plan(files)

    assert [task[1] for task in plan.tasks] == [
        "PLLFILE",
        "PLLFILE",
        "REXFILE",
        "RDFFILE",
    ]
    assert [task[0] for task in plan.tasks[:2]] == [
        "input/oracle-reports/shared.pll",
        "input/oracle-reports/z-library.pll",
    ]


def test_xml_census_classifies_assessment_features_and_redesign_blockers(
    tmp_path: Path,
) -> None:
    from ora2pbi.discovery.xml_census import census_xml

    source = tmp_path / "synthetic-assessment.xml"
    source.write_text(
        """<report name="SYNTHETIC">
  <data>
    <group name="G_PARENT">
      <group name="G_CHILD">
        <formula name="F_SIMPLE">
          <textSource>
            function F_SIMPLE return Number is
            begin return NVL(:AMOUNT, 0) + 1; end;
          </textSource>
        </formula>
        <formula name="F_COMPLEX">
          <textSource>
            function F_COMPLEX return Number is
            begin select amount into x from synthetic_table; return x; end;
          </textSource>
        </formula>
        <summary name="S_PAGE" function="sum" resetAt="page"/>
        <formatTrigger><textSource>SRW.SET_ATTR('VISIBLE', 'YES');</textSource></formatTrigger>
      </group>
    </group>
  </data>
  <layout><webSource/></layout>
  <systemParameter name="DESTYPE"/>
  <pageBreak/>
  <object><oleObject/></object>
  <javaImport>synthetic.example.Class</javaImport>
  <programUnits><textSource>
    SRW.DO_SQL('DELETE FROM synthetic_table');
    HOST('synthetic');
  </textSource></programUnits>
</report>""",
        encoding="utf-8",
    )

    census = census_xml(source, DiscoveryConfig())

    assert census.features["ORA_FORMULA_SIMPLE"] == 1
    assert census.features["ORA_FORMULA_COMPLEX"] == 1
    assert census.features["ORA_SUMMARY_PAGE_RESET"] == 1
    assert census.features["ORA_FORMAT_TRIGGER_SIMPLE"] == 1
    assert census.features["ORA_SRW_DO_SQL_DML"] == 1
    assert census.features["ORA_HOST_CALL"] == 1
    assert census.features["ORA_JAVA_IMPORT"] == 1
    assert census.features["ORA_OLE_OBJECT"] == 1
    assert census.features["ORA_WEB_LAYOUT_ONLY"] == 1
    assert census.features["ORA_PRINT_DESTINATION"] == 1
    assert census.features["ORA_PAGE_BREAK"] == 1


def test_web_source_beside_a_sectioned_paper_layout_is_not_web_only(tmp_path: Path) -> None:
    from ora2pbi.discovery.xml_census import census_xml

    source = tmp_path / "synthetic.xml"
    source.write_text(
        """<report name="SYNTHETIC">
  <data><dataSource name="Q_1"><select>SELECT 1 AS n FROM dual</select></dataSource></data>
  <layout><section name="main"><body><field name="F_N" source="N"/></body></section></layout>
  <webSource><![CDATA[<html></html>]]></webSource>
</report>""",
        encoding="utf-8",
    )

    census = census_xml(source, DiscoveryConfig())

    assert "ORA_WEB_LAYOUT_ONLY" not in census.features
    assert census.features["ORA_WEB_LAYOUT"] == 1


@pytest.mark.parametrize(
    "filename",
    ["report(1).rdf", "report).rdf", "report,1.rdf"],
)
def test_extraction_plan_rejects_source_list_delimiters(tmp_path: Path, filename: str) -> None:
    item = ScannedFile(
        relative_path=f"oracle-reports/{filename}",
        extension=".rdf",
        size_bytes=1,
        sha256="0" * 64,
        file_type="oracle-reports-rdf",
        status="needs_extraction",
    )

    plan = extraction_plan(
        [item],
        input_root=tmp_path / "input",
        output_root=tmp_path / "output",
    )

    assert plan.tasks == ()
    assert plan.rejected_paths == (item.relative_path,)


def test_discovery_records_unsupported_rwconverter_path(tmp_path: Path) -> None:
    from ora2pbi.discovery.engine import discover

    workspace = tmp_path / "workspace"
    source_dir = workspace / "input" / "oracle-reports"
    source_dir.mkdir(parents=True)
    (source_dir / "synthetic,report.rdf").write_bytes(b"synthetic-rdf-placeholder")

    result = discover(
        workspace / "input",
        workspace / "output",
        DiscoveryConfig(),
    )
    inventory = json.loads((workspace / "output" / "inventory" / "inventory.json").read_text())
    report = inventory["reports"][0]

    assert result["counts"]["extraction_script_entries"] == 0
    assert "RWCONVERTER_PATH_UNSUPPORTED" in {finding["code"] for finding in report["findings"]}
    script = (workspace / "output" / "extraction" / "rwconverter.sh").read_text()
    assert "synthetic,report.rdf" not in script


def test_xml_census_rejects_dtds(tmp_path: Path) -> None:
    from ora2pbi.discovery.xml_census import XMLCensusError, census_xml

    report = tmp_path / "synthetic-xxe.xml"
    report.write_text(
        '<!DOCTYPE report [<!ENTITY local SYSTEM "file:///synthetic-secret">]>'
        '<report name="SYNTHETIC">&local;</report>',
        encoding="utf-8",
    )

    with pytest.raises(XMLCensusError) as error:
        census_xml(report, DiscoveryConfig())

    assert error.value.code == "XML_DTD_REJECTED"


def test_xml_census_does_not_log_query_sql(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from ora2pbi.discovery.xml_census import census_xml

    report = tmp_path / "synthetic-query.xml"
    report.write_text(
        "<report><data><dataSource><select><![CDATA["
        "CREATE SYNONYM PRIVATE_MARKER FOR SECRET_OBJECT;"
        "]]></select></dataSource></data></report>",
        encoding="utf-8",
    )

    census_xml(report, DiscoveryConfig())

    assert "PRIVATE_MARKER" not in caplog.text
    assert "SECRET_OBJECT" not in caplog.text


def _copy_synthetic_workspace(destination: Path) -> None:
    shutil.copytree(EXAMPLES / "oracle-reports", destination / "input" / "oracle-reports")
    shutil.copytree(EXAMPLES / "database-schema", destination / "input" / "database-schema")


def test_discovery_matches_golden_feature_inventory(tmp_path: Path) -> None:
    from ora2pbi.discovery.catalog import build_catalogue
    from ora2pbi.discovery.engine import discover

    workspace = tmp_path / "workspace"
    _copy_synthetic_workspace(workspace)
    report_dir = workspace / "input" / "oracle-reports"
    shutil.copyfile(
        report_dir / "simple-tabular.xml",
        report_dir / "z-simple-clone.xml",
    )
    expected = json.loads(
        (ROOT / "tests" / "fixtures" / "discovery_feature_golden.json").read_text()
    )

    result = discover(
        workspace / "input",
        workspace / "output",
        DiscoveryConfig(),
    )
    inventory_path = workspace / "output" / "inventory" / "inventory.json"
    inventory = json.loads(inventory_path.read_text())
    reports = {Path(report["source_relative_path"]).name: report for report in inventory["reports"]}

    assert result["counts"]["reports_total"] == len(expected)
    assert set(reports) == set(expected)
    for filename, feature_counts in expected.items():
        report = reports[filename]
        actual = {item["code"]: item["count"] for item in report["features"]}
        assert actual == feature_counts, filename
    assert result["counts"]["catalogue_unresolved"] == 0
    assert inventory["catalogue"] == {
        "object_count": 4,
        "table_count": 3,
        "view_count": 1,
        "column_count": 10,
        "synonym_count": 2,
        "package_specification_count": 1,
        "dependency_count": 1,
    }
    catalogue = build_catalogue(workspace / "input" / "database-schema")
    assert catalogue.resolve("SYNTHETIC.ORDERS_ALIAS") == "found"
    assert catalogue.resolve("ORDERS_ALIAS") == "found"
    assert catalogue.resolve("ORDERS_SYN") == "found"
    assert catalogue.objects[("SYNTHETIC", "SYNTHETIC_ORDERS")].keys["PK_SYNTHETIC_ORDERS"] == [
        "ORDER_ID"
    ]
    clone = reports["z-simple-clone.xml"]
    assert clone["excluded"] is True
    assert clone["exclusion_rule_id"] == "EX-002"
    assert clone["duplicate_of"] == reports["simple-tabular.xml"]["report_id"]
    assert "UNKNOWN_XML_ELEMENT" in {
        finding["code"] for finding in reports["unsupported-features.xml"]["findings"]
    }
    discover(
        workspace / "input",
        workspace / "output",
        DiscoveryConfig(
            overrides=[
                DiscoveryOverride(
                    path="oracle-reports/z-simple-clone.xml",
                    action="flag",
                    reason="synthetic review override",
                )
            ]
        ),
    )
    overridden = json.loads(inventory_path.read_text())
    overridden_clone = next(
        report
        for report in overridden["reports"]
        if Path(report["source_relative_path"]).name == "z-simple-clone.xml"
    )
    assert overridden_clone["excluded"] is False
    assert overridden_clone["flag_rule_ids"] == ["FL-OVERRIDE"]


def test_discovery_marks_changed_reports_stale_without_reassigning_ids(
    tmp_path: Path,
) -> None:
    from ora2pbi.discovery.engine import discover

    workspace = tmp_path / "workspace"
    _copy_synthetic_workspace(workspace)
    source = workspace / "input" / "oracle-reports" / "simple-tabular.xml"

    discover(workspace / "input", workspace / "output", DiscoveryConfig())
    inventory_path = workspace / "output" / "inventory" / "inventory.json"

    def report_record() -> dict[str, object]:
        inventory = json.loads(inventory_path.read_text())
        return next(
            report
            for report in inventory["reports"]
            if Path(report["source_relative_path"]).name == "simple-tabular.xml"
        )

    before = report_record()
    source.write_text(source.read_text() + "\n<!-- synthetic edit -->\n")
    discover(workspace / "input", workspace / "output", DiscoveryConfig())
    changed = report_record()
    discover(workspace / "input", workspace / "output", DiscoveryConfig())
    unchanged = report_record()

    assert changed["report_id"] == before["report_id"]
    assert changed["stale"] is True
    assert changed["status"] == "discovered"
    assert unchanged["report_id"] == before["report_id"]
    assert unchanged["stale"] is False


def test_discover_cli_emits_only_the_agent_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ora2pbi.cli as cli

    repository = tmp_path / "repository"
    (repository / "config").mkdir(parents=True)
    (repository / "config" / "migration.yaml").write_text(
        "version: 1\ndatabase:\n  strategy: oracle-retained\ntargets:\n  default: paginated\n",
        encoding="utf-8",
    )
    workspace = repository / "synthetic-workspace"
    _copy_synthetic_workspace(workspace)
    monkeypatch.setattr(cli, "_repository_root", lambda: repository)
    monkeypatch.setattr(
        cli,
        "verify_repository",
        lambda _root: SimpleNamespace(passed=True),
    )

    result = CliRunner().invoke(
        cli.app,
        ["discover", "--workspace", str(workspace), "--format", "agent"],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["command"] == "discover"
    assert "report_ids" in payload and "feature_codes" in payload and "counts" in payload
    assert "business_logic" in payload
    assert "SYNTHETIC_ORDERS" not in result.stdout
    assert "oracle-reports" not in result.stdout


def test_catalogue_does_not_log_ddl_text(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    from ora2pbi.discovery.catalog import build_catalogue

    schema = tmp_path / "schema"
    schema.mkdir()
    (schema / "synthetic.sql").write_text(
        "CREATE SYNONYM PRIVATE_MARKER FOR SECRET_OBJECT;",
        encoding="utf-8",
    )

    build_catalogue(schema)

    assert "PRIVATE_MARKER" not in caplog.text
    assert "SECRET_OBJECT" not in caplog.text


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT q'[it's :IN_LITERAL]' FROM t WHERE a = :P_REAL AND b = 'x'",
        "SELECT nq'{it's}', Q'!:IN_LITERAL!' FROM t WHERE a = :p_real",
    ],
)
def test_bind_names_skip_oracle_alternative_quote_literals(sql: str) -> None:
    from ora2pbi.discovery.xml_census import bind_names

    assert bind_names(sql) == ["P_REAL"]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'PRIVATE_MARKER FROM synthetic.synthetic_orders",
        "SELECT amount * 1E AS private_marker FROM synthetic.synthetic_orders",
    ],
    ids=["unterminated-literal", "malformed-number"],
)
def test_sql_parser_failures_are_content_free_parse_errors(sql: str) -> None:
    from sqlglot.errors import ParseError

    from ora2pbi.discovery.sql_parser import parse_oracle_sql

    with pytest.raises(ParseError) as error:
        parse_oracle_sql(sql)

    assert "private_marker" not in str(error.value).casefold()
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__


_UNTERMINATED_SQL = (
    "\n        SELECT order_id, 'PRIVATE_MARKER FROM synthetic.synthetic_orders\n      "
)
_MALFORMED_SQL_REPORT = f"""<report name="SYNTHETIC_MALFORMED_SQL" DTDVersion="9.0.2.0.0">
  <data>
    <dataSource name="Q_UNTERMINATED" defaultGroupName="G_UNTERMINATED">
      <select><![CDATA[{_UNTERMINATED_SQL}]]></select>
      <group name="G_UNTERMINATED">
        <dataItem name="ORDER_ID" datatype="number"/>
        <formula name="CF_MALFORMED_NUMBER" source="CF_MALFORMED_NUMBER" datatype="number"/>
      </group>
    </dataSource>
    <dataSource name="Q_ALTERNATIVE_QUOTE" defaultGroupName="G_ALTERNATIVE_QUOTE">
      <select><![CDATA[
        SELECT q'[it's]' AS note_text, line_number FROM synthetic.synthetic_order_lines
      ]]></select>
      <group name="G_ALTERNATIVE_QUOTE">
        <dataItem name="NOTE_TEXT" datatype="character"/>
        <dataItem name="LINE_NUMBER" datatype="number"/>
      </group>
    </dataSource>
    <parameter name="P_STATUS" datatype="character">
      <listOfValues>
        <selectStatement><![CDATA[
          SELECT 'PRIVATE_MARKER FROM synthetic.synthetic_statuses
        ]]></selectStatement>
      </listOfValues>
    </parameter>
  </data>
  <programUnits>
    <function name="CF_MALFORMED_NUMBER" returnType="number">
      <textSource><![CDATA[
        function CF_MALFORMED_NUMBER return number is
        begin
          return :ORDER_ID * 1E;
        end;
      ]]></textSource>
    </function>
  </programUnits>
</report>
"""


def test_discovery_records_unparseable_sql_and_completes_the_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from ora2pbi.crd.xml_to_crd import load_crd
    from ora2pbi.discovery.engine import discover

    workspace = tmp_path / "workspace"
    report_dir = workspace / "input" / "oracle-reports"
    report_dir.mkdir(parents=True)
    (report_dir / "malformed-sql.xml").write_text(_MALFORMED_SQL_REPORT, encoding="utf-8")
    shutil.copyfile(
        EXAMPLES / "oracle-reports" / "simple-tabular.xml", report_dir / "simple-tabular.xml"
    )

    result = discover(workspace / "input", workspace / "output", DiscoveryConfig())

    inventory = json.loads((workspace / "output" / "inventory" / "inventory.json").read_text())
    reports = {Path(report["source_relative_path"]).name: report for report in inventory["reports"]}
    assert result["counts"]["reports_total"] == 2
    assert {report["status"] for report in reports.values()} == {"discovered"}
    malformed = reports["malformed-sql.xml"]
    uncertain = {
        finding["location"]["element_path"].rsplit("/", 1)[-1]
        for finding in malformed["findings"]
        if finding["code"] == "QUERY_PARSE_UNCERTAIN"
    }
    assert {"select", "selectStatement"} <= uncertain
    assert "ORA_FORMULA_COMPLEX" in {feature["code"] for feature in malformed["features"]}

    crd = load_crd(workspace / "output" / "ir" / f"{malformed['report_id']}.crd.json")
    queries = {query.name: query for query in crd.data_model.queries}
    failed = {finding.trace_id for finding in crd.findings if finding.code == "QUERY_PARSE_FAILED"}
    for name in ("Q_UNTERMINATED", "P_STATUS_LOV"):
        assert queries[name].parse_status == "failed"
        assert queries[name].id in failed
    assert queries["Q_UNTERMINATED"].sql == _UNTERMINATED_SQL
    # An alternative-quote literal is either parsed or recorded, never a crash.
    alternative_quote = queries["Q_ALTERNATIVE_QUOTE"]
    assert alternative_quote.parse_status == "parsed" or alternative_quote.id in failed
    formula = next(
        column for column in crd.data_model.derived_columns if column.name == "CF_MALFORMED_NUMBER"
    )
    assert formula.translation is not None
    assert formula.translation.status == "manual"
    assert "PRIVATE_MARKER" not in caplog.text


def test_catalogue_records_unparseable_ddl_and_reads_other_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from ora2pbi.discovery.catalog import build_catalogue

    schema = tmp_path / "schema"
    schema.mkdir()
    (schema / "a-unterminated.sql").write_text(
        "CREATE TABLE synthetic.private_marker (note VARCHAR2(10) DEFAULT 'open);",
        encoding="utf-8",
    )
    (schema / "b-valid.sql").write_text(
        "CREATE TABLE synthetic.synthetic_valid (valid_id NUMBER);",
        encoding="utf-8",
    )

    catalogue = build_catalogue(schema)

    assert "DDL_PARSE_UNCERTAIN" in {finding.code for finding in catalogue.findings}
    assert catalogue.resolve("SYNTHETIC.SYNTHETIC_VALID") == "found"
    assert "private_marker" not in caplog.text.casefold()


def test_catalogue_reads_exported_ddl_statement_by_statement(tmp_path: Path) -> None:
    from ora2pbi.discovery.catalog import build_catalogue

    schema = tmp_path / "database-schema"
    schema.mkdir()
    (schema / "export.sql").write_text(
        "-- Unable to render TABLE DDL for object SYN.ORDERS\n"
        "CREATE TABLE SYN.ORDERS \n(\n  ORDER_ID NUMBER(10, 0) NOT NULL \n"
        ", STATUS VARCHAR2(10 BYTE) DEFAULT 'NEW' \n) \nLOGGING \nTABLESPACE SYN_DATA \n"
        "STORAGE \n( \n  INITIAL 65536 \n  MAXEXTENTS UNLIMITED \n) \nNOCOMPRESS \n"
        "NOPARALLELCOMMENT ON COLUMN SYN.ORDERS.STATUS IS 'Status, as entered';"
        "ALTER TABLE SYN.ORDERS\nADD CONSTRAINT ORDERS_PK PRIMARY KEY \n(\n  ORDER_ID \n)\n"
        "ENABLECREATE TABLE SYN.CUSTOMERS ( CUSTOMER_ID NUMBER NOT NULL, NAME VARCHAR2(100) )\n",
        encoding="utf-8",
    )

    catalogue = build_catalogue(schema)

    orders = catalogue.objects[("SYN", "ORDERS")]
    assert set(catalogue.objects) == {("SYN", "ORDERS"), ("SYN", "CUSTOMERS")}
    assert orders.columns["ORDER_ID"]["nullable"] == "N"
    assert orders.columns["STATUS"]["nullable"] == "Y"
    assert orders.keys["ORDERS_PK"] == ["ORDER_ID"]
    assert list(catalogue.objects[("SYN", "CUSTOMERS")].columns) == ["CUSTOMER_ID", "NAME"]
    codes = {finding.code for finding in catalogue.findings}
    assert "DDL_READ_BY_STATEMENT" in codes
    assert "DDL_PARSE_UNCERTAIN" not in codes


def test_set_operation_branches_must_select_the_same_number_of_columns() -> None:
    from sqlglot.errors import ParseError

    from ora2pbi.crd.xml_to_crd import _select_aliases

    with pytest.raises(ParseError):
        _select_aliases("SELECT a, b FROM synthetic.t UNION ALL SELECT c FROM synthetic.u")


def test_catalogue_ignores_ddl_in_comments_and_literals(tmp_path: Path) -> None:
    from ora2pbi.discovery.catalog import build_catalogue

    schema = tmp_path / "database-schema"
    schema.mkdir()
    (schema / "export.sql").write_text(
        "-- CREATE TABLE SYN.OLD_TABLE (A NUMBER)\n"
        "COMMENT ON TABLE SYN.T IS 'CREATE TABLE SYN.FAKE (B NUMBER)';\n"
        "CREATE TABLE SYN.REAL (C NUMBER) TABLESPACE X STORAGE (INITIAL 1) "
        "NOPARALLELCOMMENT ON COLUMN SYN.REAL.C IS 'c';\n",
        encoding="utf-8",
    )

    assert set(build_catalogue(schema).objects) == {("SYN", "REAL")}


def test_cte_names_only_hide_tables_inside_their_with_clause() -> None:
    from ora2pbi.discovery.sql_parser import parse_oracle_sql, physical_tables

    statement = parse_oracle_sql(
        "SELECT o.id FROM orders o JOIN (WITH orders AS (SELECT 1 id FROM dual) "
        "SELECT id FROM orders) q ON q.id = o.id"
    )[0]

    assert [(table.db, table.name) for table in physical_tables(statement)] == [("", "orders")]


def test_columns_resolve_within_their_own_select_scope() -> None:
    from ora2pbi.crd.xml_to_crd import _resolve_columns, _select_aliases
    from ora2pbi.discovery.catalog import CatalogObject, OfflineCatalogue

    catalogue = OfflineCatalogue()
    catalogue.objects[("SYN", "T1")] = CatalogObject("SYN", "T1", "table", {"X": {}})
    catalogue.objects[("SYN", "T2")] = CatalogObject("SYN", "T2", "table", {"Y": {}})

    def statuses(sql: str) -> dict[str, tuple[str, str | None]]:
        _, columns, _, scopes = _select_aliases(sql)
        return {
            item.name: (item.status, item.table_ref)
            for item in _resolve_columns(columns, scopes, catalogue)
        }

    _, columns, _, scopes = _select_aliases(
        "SELECT a.x FROM syn.t1 a WHERE a.x > 0 UNION ALL SELECT a.y FROM syn.t2 a "
        "WHERE a.x IS NULL"
    )
    assert [
        (item.name, item.status, item.table_ref)
        for item in _resolve_columns(columns, scopes, catalogue)
    ] == [
        ("A.X", "unresolved", None),
        ("A.Y", "resolved", "SYN.T2"),
    ]

    assert statuses(
        "SELECT a.x, rownum n FROM syn.t1 a UNION ALL SELECT a.y, 0 FROM syn.t2 a ORDER BY n"
    ) == {
        "A.X": ("resolved", "SYN.T1"),
        "A.Y": ("resolved", "SYN.T2"),
        "N": ("derived", None),
        "ROWNUM": ("derived", None),
    }
    assert statuses(
        "WITH c AS (SELECT x FROM syn.t1) SELECT c.x, q.k, z FROM c "
        "JOIN (SELECT y k FROM syn.t2) q ON 1 = 1 JOIN syn.missing_view m ON 1 = 1"
    ) == {
        "C.X": ("derived", None),
        "Q.K": ("derived", None),
        "X": ("resolved", "SYN.T1"),
        "Y": ("resolved", "SYN.T2"),
        "Z": ("unresolved", None),
    }
    assert statuses("SELECT job_id FROM (SELECT y job_id FROM syn.t2)") == {
        "JOB_ID": ("derived", None),
        "Y": ("resolved", "SYN.T2"),
    }

