"""Local inventory artefacts and customer-run extraction script generation."""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass
from pathlib import Path

from ora2pbi.crd.models import CommonReportDefinition
from ora2pbi.discovery.models import InventoryDocument, InventoryReport
from ora2pbi.discovery.scanner import ScannedFile
from ora2pbi.naming import migration_report_path, report_names, with_names

_SOURCE_LIST_DELIMITERS = re.compile(r"[(),]")
# PowerShell ends a single-quoted string at any of these, not only at the ASCII apostrophe.
_POWERSHELL_QUOTES = re.compile("['\u2018\u2019\u201a\u201b]")


@dataclass(frozen=True)
class ExtractionPlan:
    tasks: tuple[tuple[str, str, str], ...]
    rejected_paths: tuple[str, ...]


def _csv_content(inventory: InventoryDocument) -> str:
    columns = (
        "record_type",
        "report_id",
        "file_path",
        "file_type",
        "size_bytes",
        "source_report_name",
        "source_relative_path",
        "source_format",
        "source_file_hash",
        "status",
        "stale",
        "excluded",
        "duplicate_of",
        "paired_with",
        "feature_codes",
        "feature_counts",
        "dependencies",
        "finding_codes",
    )
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=columns)
    writer.writeheader()
    report_by_file = {
        path.casefold(): report.report_id
        for report in inventory.reports
        for path in report.source_files
    }
    for source in inventory.files:
        writer.writerow(
            {
                "record_type": "file",
                "report_id": source.report_id
                or report_by_file.get(source.relative_path.casefold(), ""),
                "file_path": source.relative_path,
                "file_type": source.file_type,
                "size_bytes": source.size_bytes,
                "source_file_hash": source.sha256 or "",
                "status": source.status,
                "paired_with": source.paired_with or "",
            }
        )
    for report in inventory.reports:
        writer.writerow(
            {
                "record_type": "report",
                "report_id": report.report_id,
                "file_path": "",
                "file_type": "",
                "size_bytes": "",
                "source_report_name": report.source_report_name,
                "source_relative_path": report.source_relative_path,
                "source_format": report.source_format,
                "source_file_hash": report.source_file_hash,
                "status": report.status,
                "stale": report.stale,
                "excluded": report.excluded,
                "duplicate_of": report.duplicate_of or "",
                "paired_with": "",
                "feature_codes": ";".join(feature.code for feature in report.features),
                "feature_counts": json.dumps(
                    {feature.code: feature.count for feature in report.features},
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                "dependencies": ";".join(report.dependencies),
                "finding_codes": ";".join(finding.code for finding in report.findings),
            }
        )
    return stream.getvalue()


def _markdown_content(inventory: InventoryDocument) -> str:
    lines = [
        "# Oracle Reports discovery inventory",
        "",
        f"Reports inventoried: {len(inventory.reports)}",
        f"Files classified: {len(inventory.files)}",
        f"Catalogue objects: {inventory.catalogue.object_count}",
        "",
        "| Report | Source | Format | Status | Features | Findings |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for report in inventory.reports:
        feature_summary = (
            ", ".join(f"{item.code}: {item.count}" for item in report.features) or "None"
        )
        lines.append(
            "| "
            + " | ".join(
                (
                    report.report_id,
                    report.source_relative_path.replace("|", r"\|"),
                    report.source_format,
                    report.status,
                    feature_summary.replace("|", r"\|"),
                    str(len(report.findings)),
                )
            )
            + " |"
        )
    lines.extend(["", "Discovery counts files and static report features only."])
    return "\n".join(lines) + "\n"


def write_inventory_outputs(inventory: InventoryDocument, output_root: Path) -> None:
    target = output_root / "inventory"
    target.mkdir(parents=True, exist_ok=True)
    (target / "inventory.json").write_text(
        inventory.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    (target / "inventory.csv").write_text(_csv_content(inventory), encoding="utf-8", newline="")
    names = report_names((item.report_id, item.source_report_name) for item in inventory.reports)
    (target / "inventory.md").write_text(
        with_names(_markdown_content(inventory), names), encoding="utf-8", newline="\n"
    )


def _shell_literal(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _powershell_literal(value: str) -> str:
    return "'" + _POWERSHELL_QUOTES.sub(lambda match: match.group() * 2, value) + "'"


def extraction_plan(
    files: list[ScannedFile],
    input_root: Path | None = None,
    output_root: Path | None = None,
) -> ExtractionPlan:
    by_stem = {
        (
            Path(item.relative_path).parent.as_posix().casefold(),
            Path(item.relative_path).stem.casefold(),
            Path(item.relative_path).suffix.casefold(),
        )
        for item in files
    }
    tasks: list[tuple[str, str, str]] = []
    rejected_paths: list[str] = []
    ordered_files = sorted(
        files,
        key=lambda value: (value.relative_path.casefold(), value.relative_path),
    )
    for item in ordered_files:
        source = Path(item.relative_path)
        extension = source.suffix.casefold()
        if extension == ".rdf":
            source_type, target_extension = "RDFFILE", ".xml"
        elif extension == ".rex":
            source_type, target_extension = "REXFILE", ".xml"
        elif extension == ".jsp":
            source_type, target_extension = "JSPFILE", ".xml"
        elif extension == ".pll":
            source_type, target_extension = "PLLFILE", ".pld"
            if (source.parent.as_posix().casefold(), source.stem.casefold(), ".pld") in by_stem:
                continue
        else:
            continue
        if (
            target_extension == ".xml"
            and (source.parent.as_posix().casefold(), source.stem.casefold(), ".xml") in by_stem
        ):
            continue
        destination = Path("extraction") / "converted" / source.with_suffix(target_extension)
        source_path = (
            (input_root / source) if input_root is not None else (Path("input") / source)
        )
        destination_path = (
            (output_root / destination)
            if output_root is not None
            else (Path("output") / destination)
        )
        if _SOURCE_LIST_DELIMITERS.search(str(source_path)) or _SOURCE_LIST_DELIMITERS.search(
            str(destination_path)
        ):
            rejected_paths.append(item.relative_path)
            continue
        source_relative = (Path("input") / source).as_posix()
        destination_relative = (Path("output") / destination).as_posix()
        tasks.append((source_relative, source_type, destination_relative))
    tasks.sort(key=lambda task: (task[1] != "PLLFILE", task[0].casefold(), task[0]))
    return ExtractionPlan(tuple(tasks), tuple(rejected_paths))


_BASH_PRELUDE = r"""
# Every source is checked after conversion: a missing, empty or malformed result is a failure,
# whatever the converter's exit code. The script never stops silently.
converted=0
skipped=0
failed=0
failures=""

check_output() {
  if [ ! -f "$1" ]; then
    printf '%s' "no output file was written"
  elif [ ! -s "$1" ]; then
    printf '%s' "the output file is empty"
  elif [ "$2" = "XMLFILE" ] && ! grep -q '<report[[:space:]>]' "$1"; then
    printf '%s' "the output has no <report> element"
  elif [ "$2" = "XMLFILE" ] && command -v xmllint >/dev/null 2>&1 \
      && ! xmllint --noout --nonet "$1" >/dev/null 2>&1; then
    printf '%s' "the output is not well-formed XML"
  fi
}

extract() {
  source_relative="$1"
  source_type="$2"
  destination_type="$3"
  destination_relative="$4"
  case "$destination_relative" in
    */../*|*/..)
      printf 'Refusing a destination outside output/extraction/converted: %s\n' \
        "$destination_relative" >&2
      exit 2
      ;;
    output/extraction/converted/?*) ;;
    *)
      printf 'Refusing a destination outside output/extraction/converted: %s\n' \
        "$destination_relative" >&2
      exit 2
      ;;
  esac
  source_path="$workspace/$source_relative"
  destination_path="$workspace/$destination_relative"
  if [ -e "$destination_path" ]; then
    if [ -z "$(check_output "$destination_path" "$destination_type")" ]; then
      printf 'SKIPPED %s: already extracted; delete %s to extract it again\n' \
        "$source_relative" "$destination_relative"
      skipped=$((skipped + 1))
      return 0
    fi
    rm -f "$destination_path"
  fi
  mkdir -p "$(dirname -- "$destination_path")"
  set +e
  "$converter" "BATCH=YES" "OVERWRITE=NO" "STYPE=$source_type" "SOURCE=$source_path" \
    "DTYPE=$destination_type" "DEST=$destination_path"
  code=$?
  set -e
  if [ "$code" -ne 0 ]; then
    problem="rwconverter exited with code $code"
  else
    problem="$(check_output "$destination_path" "$destination_type")"
  fi
  if [ -n "$problem" ]; then
    printf 'FAILED %s: %s\n' "$source_relative" "$problem" >&2
    failed=$((failed + 1))
    failures="$failures
  $source_relative: $problem"
  else
    printf 'OK %s\n' "$source_relative"
    converted=$((converted + 1))
  fi
}
"""

_POWERSHELL_PRELUDE = r"""
# Every source is checked after conversion: a missing, empty or malformed result is a failure,
# whatever the converter's exit code. The script never stops silently.
if ($converterPath -match '\.(bat|cmd)$') {
    $converterText = Get-Content -LiteralPath $converterPath -Raw
    if ($converterText -match '\$\$domain_home\$\$') {
        throw ("$converterPath is Oracle's unconfigured template. Use the Reports domain's " +
            "reports\bin\rwconverter.bat, or run scripts\extraction\new-rwconverter-wrapper.ps1.")
    }
    if ($converterText -match '(?im)^\s*start\s+\S*rwconverter') {
        throw ("$converterPath starts the converter with 'start', which returns before it " +
            "converts anything and always reports success. Run " +
            "scripts\extraction\new-rwconverter-wrapper.ps1 and set ORA2PBI_RWCONVERTER " +
            "to the wrapper it creates.")
    }
}
$script:converted = 0
$script:skipped = 0
$script:failures = New-Object System.Collections.Generic.List[string]
$separator = [System.IO.Path]::DirectorySeparatorChar
$convertedRoot = [System.IO.Path]::GetFullPath(
    (Join-Path $workspace 'output/extraction/converted')) + $separator

function Get-ExtractProblem([string]$Path, [string]$Kind) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return 'no output file was written' }
    if ((Get-Item -LiteralPath $Path).Length -eq 0) { return 'the output file is empty' }
    if ($Kind -ne 'XMLFILE') { return $null }
    $settings = New-Object System.Xml.XmlReaderSettings
    $settings.DtdProcessing = [System.Xml.DtdProcessing]::Ignore
    $settings.XmlResolver = $null
    $reader = $null
    try {
        $reader = [System.Xml.XmlReader]::Create($Path, $settings)
        $null = $reader.MoveToContent()
        $root = $reader.LocalName
        while ($reader.Read()) { }
    } catch {
        return 'the output is not well-formed XML'
    } finally {
        if ($reader) { $reader.Close() }
    }
    if ($root -ne 'report') { return "the XML root is <$root>, not <report>" }
    return $null
}

function Invoke-Extraction([string]$Source, [string]$Type, [string]$DestinationType,
        [string]$Destination) {
    if ($args.Count -or -not $Source -or -not $Type -or -not $DestinationType -or
            -not $Destination) {
        throw 'The extraction script is damaged; run ora2pbi discover to write it again.'
    }
    $sourcePath = Join-Path $workspace $Source
    $destinationPath = [System.IO.Path]::GetFullPath((Join-Path $workspace $Destination))
    if (-not $destinationPath.StartsWith($convertedRoot, [System.StringComparison]::Ordinal)) {
        throw "Refusing a destination outside output/extraction/converted: $Destination"
    }
    if (Test-Path -LiteralPath $destinationPath -PathType Container) {
        throw "The destination is a folder: $Destination"
    }
    if (Test-Path -LiteralPath $destinationPath) {
        if (-not (Get-ExtractProblem $destinationPath $DestinationType)) {
            Write-Output ("SKIPPED ${Source}: already extracted; " +
                "delete $Destination to extract it again")
            $script:skipped++
            return
        }
        Remove-Item -LiteralPath $destinationPath -Force
    }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $destinationPath) | Out-Null
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    & $converterPath 'BATCH=YES' 'OVERWRITE=NO' "STYPE=$Type" ("SOURCE=" + $sourcePath) `
        "DTYPE=$DestinationType" ("DEST=" + $destinationPath) 2>&1 | Out-Host
    $code = $LASTEXITCODE
    $ErrorActionPreference = $previous
    if ($code -ne 0) {
        $problem = "rwconverter exited with code $code"
    } else {
        $problem = Get-ExtractProblem $destinationPath $DestinationType
    }
    if ($problem) {
        Write-Output "FAILED ${Source}: $problem"
        $script:failures.Add("${Source}: $problem")
    } else {
        Write-Output "OK $Source"
        $script:converted++
    }
}
"""


def write_rwconverter_scripts(
    files: list[ScannedFile],
    output_root: Path,
    input_root: Path | None = None,
    plan: ExtractionPlan | None = None,
) -> int:
    plan = plan or extraction_plan(files, input_root, output_root)
    tasks = plan.tasks
    target = output_root / "extraction"
    target.mkdir(parents=True, exist_ok=True)
    bash_lines = [
        "#!/usr/bin/env bash",
        "set -eu",
        'script_dir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"',
        'workspace="$(cd "$script_dir/../.." && pwd)"',
        "",
    ]
    powershell_lines = [
        "$ErrorActionPreference = 'Stop'",
        "$workspace = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)",
        "",
    ]
    if tasks:
        bash_lines.extend(
            [
                'case "$workspace" in',
                "  *'('*|*')'*|*,*)",
                (
                    '    printf "%s\\n" "rwconverter cannot parse workspace paths containing '
                    'parentheses or commas; set ORA2PBI_WORKSPACE to a folder without them" >&2'
                ),
                "    exit 2",
                "    ;;",
                "esac",
                "",
                'if [ -n "${ORA2PBI_RWCONVERTER:-}" ]; then',
                '  converter="$ORA2PBI_RWCONVERTER"',
                "elif command -v rwconverter.sh >/dev/null 2>&1; then",
                '  converter="$(command -v rwconverter.sh)"',
                "elif command -v rwconverter >/dev/null 2>&1; then",
                '  converter="$(command -v rwconverter)"',
                "else",
                (
                    '  printf "%s\\n" "rwconverter not found; set ORA2PBI_RWCONVERTER or add '
                    'DOMAIN_HOME/reports/bin to PATH" >&2'
                ),
                "  exit 127",
                "fi",
                'if [ -f "$converter" ] && grep -q \'\\$\\$domain_home\\$\\$\' "$converter"; then',
                (
                    '  printf "%s\\n" "$converter is Oracle\'s unconfigured template; use the '
                    'Reports domain\'s reports/bin/rwconverter.sh" >&2'
                ),
                "  exit 2",
                "fi",
                *_BASH_PRELUDE.strip("\n").splitlines(),
                "",
            ]
        )
        powershell_lines.extend(
            [
                "if ($workspace -match '[(),]') {",
                (
                    "    throw ('rwconverter does not accept paths with parentheses or commas; ' +"
                ),
                "        'set ORA2PBI_WORKSPACE to a folder without them')",
                "}",
                "$converterPath = $env:ORA2PBI_RWCONVERTER",
                "if (-not $converterPath) {",
                "    $candidateNames = @('rwconverter.bat', 'rwconverter.exe', 'rwconverter')",
                "    foreach ($candidate in $candidateNames) {",
                (
                    "        $converter = Get-Command -Name $candidate "
                    "-CommandType Application -ErrorAction SilentlyContinue"
                ),
                "        if ($converter) { $converterPath = $converter.Source; break }",
                "    }",
                "    if (-not $converterPath) {",
                (
                    "        throw 'rwconverter not found; set ORA2PBI_RWCONVERTER or add "
                    "DOMAIN_HOME/reports/bin to PATH'"
                ),
                "    }",
                "} elseif (-not (Test-Path -LiteralPath $converterPath -PathType Leaf)) {",
                (
                    "    $converter = Get-Command -Name $converterPath "
                    "-CommandType Application -ErrorAction Stop"
                ),
                "    $converterPath = $converter.Source",
                "}",
                *_POWERSHELL_PRELUDE.strip("\n").splitlines(),
                "",
            ]
        )
    for source, source_type, destination in tasks:
        destination_type = "PLDFILE" if source_type == "PLLFILE" else "XMLFILE"
        bash_lines.append(
            f"extract {_shell_literal(source)} {source_type} {destination_type} "
            f"{_shell_literal(destination)}"
        )
        powershell_lines.append(
            f"Invoke-Extraction {_powershell_literal(source)} '{source_type}' "
            f"'{destination_type}' {_powershell_literal(destination)}"
        )
    if tasks:
        bash_lines.extend(
            [
                "",
                'printf "Extraction summary: %s converted, %s already extracted, %s failed\\n" '
                '"$converted" "$skipped" "$failed"',
                'if [ "$failed" -ne 0 ]; then',
                '  printf "Failed sources:%s\\n" "$failures" >&2',
                "  exit 1",
                "fi",
            ]
        )
        powershell_lines.extend(
            [
                "",
                "Write-Output (\"Extraction summary: $script:converted converted, \" +",
                "    \"$script:skipped already extracted, $($script:failures.Count) failed\")",
                "if ($script:failures.Count -gt 0) {",
                "    Write-Output 'Failed sources:'",
                "    $script:failures | ForEach-Object { Write-Output \"  $_\" }",
                "    exit 1",
                "}",
                "exit 0",
            ]
        )
    else:
        bash_lines.append('printf "%s\\n" "No extraction candidates were found."')
        powershell_lines.append("Write-Output 'No extraction candidates were found.'")
    (target / "rwconverter.sh").write_text(
        "\n".join(bash_lines) + "\n", encoding="utf-8", newline="\n"
    )
    (target / "rwconverter.ps1").write_text(
        "\n".join(powershell_lines) + "\n", encoding="utf-8-sig", newline="\n"
    )
    return len(tasks)


def _discovery_section(report: InventoryReport, name: str) -> str:
    lines = [
        "<!-- PHASE:DISCOVERY -->",
        "## 1. Discovery and inventory",
        "",
        f"- **Report:** {name}",
        f"- **Source:** `{report.source_relative_path}` (`{report.source_format}`)",
        f"- **SHA-256:** `{report.source_file_hash}`",
        f"- **Status:** {report.status}",
        f"- **Stale:** {'Yes' if report.stale else 'No'}",
        "",
        "### Feature census",
        "",
        "| Feature code | Count |",
        "| --- | ---: |",
    ]
    if report.features:
        lines.extend(f"| {item.code} | {item.count} |" for item in report.features)
    else:
        lines.append("| None | 0 |")
    lines.extend(["", "### Findings", ""])
    if report.findings:
        lines.extend(
            f"- **{finding.code}** ({finding.severity}): {finding.message}"
            + (
                f" at `{finding.location.element_path}`"
                + (f", line {finding.location.line}" if finding.location.line else "")
                if finding.location
                else ""
            )
            for finding in report.findings
        )
    else:
        lines.append("No discovery findings recorded.")
    lines.extend(
        [
            "",
            "### Dependencies",
            "",
            *(
                [f"- `{dependency}`" for dependency in report.dependencies]
                if report.dependencies
                else ["No dependencies extracted."]
            ),
            "",
        ]
    )
    return "\n".join(lines)


def _business_logic_section(crd: CommonReportDefinition | None) -> str:
    lines = [
        "<!-- PHASE:BUSINESS_LOGIC -->",
        "## Business logic extraction",
        "",
    ]
    if crd is None:
        lines.extend(["Not available: current XML was not parsed successfully."])
        return "\n".join(lines)
    lines.extend(
        [
            "| Component type | Trace ID | Translation status |",
            "| --- | --- | --- |",
        ]
    )
    if crd.features:
        lines.extend(
            f"| {feature.code} | `{feature.trace_id}` | {feature.status} |"
            for feature in crd.features
        )
    else:
        lines.append("| None | - | No components |")
    lines.extend(["", "See the Common Report Definition for source mappings and findings."])
    return "\n".join(lines)


def update_consolidated_report(
    report: InventoryReport,
    reports_root: Path,
    crd: CommonReportDefinition | None = None,
    business_logic_processed: bool = False,
    names: dict[str, str] | None = None,
) -> None:
    reports_root.mkdir(parents=True, exist_ok=True)
    names = names or {}
    name = names.get(report.report_id, report.report_id)
    path = migration_report_path(reports_root, report.report_id, names)
    if path.exists():
        existing = path.read_text(encoding="utf-8")
    else:
        existing = (
            f"# Migration report — {name}\n\n"
            "<!-- PHASE:DISCOVERY -->\n"
            "<!-- PHASE:BUSINESS_LOGIC -->\n## Business logic extraction\n\n"
            "Not available: no CRD was produced.\n\n"
            "<!-- PHASE:ASSESSMENT -->\n## 2. Assessment\n\nNot started.\n\n"
            "<!-- PHASE:CONVERSION -->\n## 3. Conversion\n\nNot started.\n\n"
            "<!-- PHASE:VALIDATION -->\n## 4. Validation\n\nNot started.\n\n"
            "<!-- PHASE:ACTIONS -->\n## Consolidated Action Items\n\nNone recorded.\n"
        )
    marker = "<!-- PHASE:DISCOVERY -->"
    start = existing.find(marker)
    if start < 0:
        existing = existing.rstrip() + "\n\n" + _discovery_section(report, name) + "\n"
    else:
        end = existing.find("<!-- PHASE:", start + len(marker))
        if end < 0:
            end = len(existing)
        existing = existing[:start] + _discovery_section(report, name) + "\n" + existing[end:]
    if crd is not None or business_logic_processed:
        marker = "<!-- PHASE:BUSINESS_LOGIC -->"
        start = existing.find(marker)
        section = _business_logic_section(crd)
        if start < 0:
            assessment_marker = "<!-- PHASE:ASSESSMENT -->"
            start = existing.find(assessment_marker)
            if start < 0:
                existing = existing.rstrip() + "\n\n" + section + "\n"
            else:
                existing = existing[:start] + section + "\n\n" + existing[start:]
        else:
            end = existing.find("<!-- PHASE:", start + len(marker))
            if end < 0:
                end = len(existing)
            existing = existing[:start] + section + "\n" + existing[end:]
    path.write_text(with_names(existing, names), encoding="utf-8", newline="\n")
