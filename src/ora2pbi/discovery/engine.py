"""Discovery orchestration and persistent inventory synchronisation."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from ora2pbi import __version__
from ora2pbi.crd.models import CommonReportDefinition
from ora2pbi.crd.xml_to_crd import build_crd, write_crd
from ora2pbi.discovery.catalog import OfflineCatalogue, build_catalogue
from ora2pbi.discovery.config import DiscoveryConfig
from ora2pbi.discovery.models import (
    DiscoveryFinding,
    FeatureCount,
    FileInventory,
    InventoryDocument,
    InventoryReport,
    QueryReference,
    SourceLocation,
)
from ora2pbi.discovery.outputs import (
    extraction_plan,
    update_consolidated_report,
    write_inventory_outputs,
    write_rwconverter_scripts,
)
from ora2pbi.discovery.scanner import (
    REPORT_EXTENSIONS,
    ScannedFile,
    classify_report_name,
    exact_duplicate_groups,
    near_duplicate_pairs,
    scan_input,
)
from ora2pbi.discovery.xml_census import (
    XMLCensusError,
    census_xml,
    features_from_census,
)
from ora2pbi.naming import report_names
from ora2pbi.register import (
    MigrationRegister,
    MigrationRegisterEntry,
    export_csv,
    export_json,
    export_markdown,
)
from ora2pbi.state import InvalidTransition, WorkItemStore, WorkStatus

_UNSUPPORTED_FEATURES = {
    "ORA_LEXICAL_PARAMETER",
    "ORA_BETWEEN_PAGES_TRIGGER",
    "ORA_CHART",
    "ORA_SUBREPORT",
    "ORA_DRILL_LINK",
    "ORA_SRW_USER_EXIT",
    "ORA_SRW_DO_SQL",
    "ORA_SRW_RUN_REPORT",
    "ORA_PLACEHOLDER_COLUMN",
}
_BUSINESS_LOGIC_COMPONENT_LIMIT = 100


def _business_logic_payload(
    report_id: str, crd: CommonReportDefinition, include_components: bool
) -> dict[str, Any]:
    """Summarise CRD features; list components only for an explicit single report."""
    feature_counts: dict[str, Counter[str]] = {}
    for feature in crd.features:
        feature_counts.setdefault(feature.code, Counter())[feature.status] += 1
    payload: dict[str, Any] = {
        "report_id": report_id,
        "counts": dict(sorted(Counter(feature.status for feature in crd.features).items())),
        "feature_counts": {
            code: dict(sorted(counts.items())) for code, counts in sorted(feature_counts.items())
        },
    }
    if include_components:
        # Component references are ordinals into the CRD's deterministic
        # feature order; trace IDs embed customer object names.
        listed = crd.features[:_BUSINESS_LOGIC_COMPONENT_LIMIT]
        payload["components"] = [
            {
                "component_ref": f"{report_id}:C{ordinal:04d}",
                "feature_code": feature.code,
                "status": feature.status,
                "trace_id": feature.trace_id,
            }
            for ordinal, feature in enumerate(listed, 1)
        ]
        payload["omitted_components"] = len(crd.features) - len(listed)
    return payload


@dataclass(frozen=True)
class ReportCandidate:
    primary: ScannedFile
    xml: ScannedFile | None
    files: tuple[ScannedFile, ...]

    @property
    def relative_path(self) -> str:
        return self.primary.relative_path


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return default
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Unable to read discovery state file {path.name}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"Discovery state file {path.name} must contain an object")
    return value


def _candidate_reports(files: list[ScannedFile]) -> list[ReportCandidate]:
    xml_files = {
        item.relative_path.casefold(): item
        for item in files
        if item.file_type == "oracle-reports-xml"
        or item.extension == ".xml"
        and item.relative_path.casefold().startswith("oracle-reports/")
    }
    legacy = [item for item in files if item.extension in REPORT_EXTENSIONS and item.readable]
    paired_xml: set[str] = set()
    candidates: list[ReportCandidate] = []
    for source in legacy:
        if source.extension == ".rep":
            candidates.append(ReportCandidate(source, None, (source,)))
            continue
        sibling = Path(source.relative_path).with_suffix(".xml").as_posix().casefold()
        extracted = xml_files.get(sibling)
        if extracted is not None:
            paired_xml.add(extracted.relative_path.casefold())
            candidates.append(ReportCandidate(source, extracted, (source, extracted)))
        else:
            candidates.append(ReportCandidate(source, None, (source,)))
    for item in xml_files.values():
        if item.relative_path.casefold() not in paired_xml:
            candidates.append(ReportCandidate(item, item, (item,)))
    return sorted(candidates, key=lambda item: item.relative_path.casefold())


def _fingerprint(files: tuple[ScannedFile, ...]) -> str:
    digest = hashlib.sha256()
    for item in sorted(files, key=lambda value: value.relative_path.casefold()):
        digest.update(item.relative_path.encode("utf-8"))
        digest.update(b"\0")
        digest.update((item.sha256 or "").encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def _catalogue_fingerprint(files: list[ScannedFile]) -> str:
    relevant = [
        item for item in files if item.relative_path.casefold().startswith("database-schema/")
    ]
    return _fingerprint(tuple(relevant))


def _assign_ids(candidates: list[ReportCandidate], state: dict[str, Any]) -> dict[str, str]:
    reports = state.get("reports", {})
    if not isinstance(reports, dict):
        raise ValueError("Discovery state has an invalid report-ID map")
    next_id = state.get("next_id", 1)
    if type(next_id) is not int or next_id < 1:
        raise ValueError("Discovery state has an invalid next report ID")
    assigned: dict[str, str] = {}
    known_ids = {
        value.get("report_id")
        for value in reports.values()
        if isinstance(value, dict) and isinstance(value.get("report_id"), str)
    }
    for candidate in candidates:
        prior = reports.get(candidate.relative_path)
        if isinstance(prior, dict) and isinstance(prior.get("report_id"), str):
            assigned[candidate.relative_path] = prior["report_id"]
            continue
        while f"RPT-{next_id:04d}" in known_ids:
            next_id += 1
        report_id = f"RPT-{next_id:04d}"
        next_id += 1
        known_ids.add(report_id)
        assigned[candidate.relative_path] = report_id
    state["next_id"] = next_id
    return assigned


def _add_finding(
    findings: list[DiscoveryFinding],
    code: str,
    message: str,
    severity: Literal["info", "warning", "error"] = "warning",
    location: SourceLocation | None = None,
) -> None:
    findings.append(
        DiscoveryFinding(code=code, severity=severity, message=message, location=location)
    )


_ANALYSIS_FAILED = (
    "The report's XML could not be analysed, so it is not converted; extract or export it "
    "again, and report the problem with a synthetic example if it happens again"
)


def _mark_analysis_failed(report: InventoryReport) -> None:
    """Record a report that could not be analysed, dropping its partial results."""
    report.status = "invalid_xml"
    report.features = []
    report.queries = []
    report.dependencies = []
    report.findings = []
    _add_finding(report.findings, "REPORT_ANALYSIS_FAILED", _ANALYSIS_FAILED, severity="error")


def _resolve_query_tables(
    queries: list[QueryReference],
    catalogue: OfflineCatalogue,
    findings: list[DiscoveryFinding],
) -> None:
    for query in queries:
        for table in query.table_references:
            resolution = catalogue.resolve(table)
            if resolution == "found":
                continue
            query.unresolved_tables.append(table)
            code = (
                "AMBIGUOUS_CATALOGUE_OBJECT"
                if resolution == "ambiguous"
                else ("MISSING_CATALOGUE_OBJECT")
            )
            _add_finding(
                findings,
                code,
                f"Query dependency {table} is {resolution} in the offline catalogue",
                location=SourceLocation(element_path=query.element_path, line=query.line),
            )


def _attach_dependencies(
    report: InventoryReport,
    all_files: list[ScannedFile],
) -> None:
    by_path = {item.relative_path.casefold() for item in all_files}
    by_name = {Path(item.relative_path).name.casefold() for item in all_files}
    source_parent = Path(report.source_relative_path).parent
    for dependency in report.dependencies:
        dependency_path = Path(dependency.replace("\\", "/"))
        if (
            "." not in dependency
            and "/" not in dependency
            and "\\" not in dependency
        ):
            continue
        candidate = (source_parent / dependency_path).as_posix().casefold()
        if (
            candidate in by_path
            or dependency_path.name.casefold() in by_name
        ):
            continue
        if dependency_path.suffix.casefold() in {
            ".pll",
            ".pld",
            ".png",
            ".jpg",
            ".jpeg",
            ".gif",
            ".bmp",
            ".ttf",
            ".otf",
        }:
            code = (
                "MISSING_ATTACHED_LIBRARY"
                if dependency_path.suffix.casefold() in {".pll", ".pld"}
                else "MISSING_EXTERNAL_FILE"
            )
            _add_finding(
                report.findings, code, f"Referenced dependency {dependency} is not present"
            )


def _make_report(
    candidate: ReportCandidate,
    report_id: str,
    input_root: Path,
    catalogue: OfflineCatalogue,
    all_files: list[ScannedFile],
    previous: InventoryReport | None,
    previous_fingerprint: str | None,
    config: DiscoveryConfig,
) -> tuple[InventoryReport, str, CommonReportDefinition | None]:
    source = candidate.primary
    fingerprint = _fingerprint(candidate.files)
    source_changed = previous is not None and previous_fingerprint != fingerprint
    findings: list[DiscoveryFinding] = []
    features: list[FeatureCount] = []
    queries: list[QueryReference] = []
    dependencies: list[str] = []
    crd: CommonReportDefinition | None = None
    analysis_failed = False
    status: Literal["discovered", "needs_extraction", "inventory_only", "invalid_xml", "stale"]
    if candidate.xml is None:
        if source.extension == ".rep":
            status = "inventory_only"
            _add_finding(
                findings,
                "REP_ORIGINAL_REQUIRED",
                "A .rep runfile is inventory-only; request the original .rdf or Oracle Reports XML",
            )
        else:
            status = "needs_extraction"
            _add_finding(
                findings,
                "EXTRACTION_REQUIRED",
                "Source requires customer-run rwconverter extraction before XML census",
            )
    else:
        status = "discovered"
        try:
            census = census_xml(input_root / candidate.xml.relative_path, config)
        except XMLCensusError as exc:
            status = "invalid_xml"
            _add_finding(findings, exc.code, str(exc), severity="error")
        except Exception:
            # One report must not stop the run. The exception text can quote customer
            # names or SQL, so only a code is kept.
            analysis_failed = True
        else:
            try:
                features = features_from_census(census)
                queries = census.queries
                dependencies = census.dependencies
                findings.extend(census.findings)
                _resolve_query_tables(queries, catalogue, findings)
                crd = build_crd(
                    report_id=report_id,
                    source_relative_path=candidate.xml.relative_path,
                    source_format="xml",
                    source_hash=candidate.xml.sha256 or "0" * 64,
                    census=census,
                    catalogue=catalogue,
                )
            except Exception:
                analysis_failed = True
    report = InventoryReport(
        report_id=report_id,
        source_report_name=Path(source.relative_path).stem,
        source_relative_path=source.relative_path,
        source_format=source.extension.lstrip("."),
        source_file_hash=source.sha256 or "0" * 64,
        source_files=[item.relative_path for item in candidate.files],
        # The report was just rebuilt from its current source, so it keeps its real status;
        # stale only records that the source changed and downstream results must be redone.
        status=status,
        stale=source_changed,
        features=features,
        queries=queries,
        dependencies=sorted(set(dependencies)),
        findings=findings,
    )
    if analysis_failed:
        _mark_analysis_failed(report)
        return report, fingerprint, None
    _attach_dependencies(report, all_files)
    return report, fingerprint, crd


def _apply_decisions(
    reports: list[InventoryReport],
    files: list[ScannedFile],
    config: DiscoveryConfig,
) -> tuple[int, int]:
    for report in reports:
        report.excluded = False
        report.exclusion_rule_id = None
        report.exclusion_reason = None
        report.flag_rule_ids.clear()
        report.flag_reasons.clear()
        report.duplicate_of = None
        report.near_duplicate_of.clear()
    report_by_file = {
        source.casefold(): report for report in reports for source in report.source_files
    }
    exact_pairs = exact_duplicate_groups(files)
    exact_duplicate_count = 0
    for group in exact_pairs:
        members = sorted(
            {
                report_by_file[path.casefold()].report_id
                for path in group
                if path.casefold() in report_by_file
            }
        )
        if len(members) < 2:
            continue
        exact_duplicate_count += 1
        for report_id in members[1:]:
            report = next(item for item in reports if item.report_id == report_id)
            report.duplicate_of = members[0]
            report.excluded = True
            report.exclusion_rule_id = "EX-002"
            report.exclusion_reason = "Exact duplicate source content"
    near_pairs = near_duplicate_pairs(files, config)
    near_count = 0
    for first_path, second_path in near_pairs:
        left = report_by_file.get(first_path.casefold())
        right = report_by_file.get(second_path.casefold())
        if left is None or right is None or left.report_id == right.report_id:
            continue
        near_count += 1
        left.near_duplicate_of.append(right.report_id)
        right.near_duplicate_of.append(left.report_id)
        left.flag_rule_ids.append("FL-003")
        right.flag_rule_ids.append("FL-003")
        left.flag_reasons.append("Near-duplicate XML content; human review required")
        right.flag_reasons.append("Near-duplicate XML content; human review required")

    overrides = {item.path.casefold(): item for item in config.overrides}
    for report in reports:
        override = overrides.get(report.source_relative_path.casefold())
        if override is not None:
            report.flag_rule_ids.clear()
            report.flag_reasons.clear()
            if override.action == "exclude":
                report.excluded = True
                report.exclusion_rule_id = "EX-OVERRIDE"
                report.exclusion_reason = override.reason
            elif override.action == "flag":
                report.excluded = False
                report.exclusion_rule_id = None
                report.exclusion_reason = None
                report.flag_rule_ids.append("FL-OVERRIDE")
                report.flag_reasons.append(override.reason)
            else:
                report.excluded = False
                report.exclusion_rule_id = None
                report.exclusion_reason = None
                report.flag_rule_ids.clear()
                report.flag_reasons.clear()
            continue
        if report.excluded:
            continue
        rule_id, reason = classify_report_name(report.source_relative_path)
        if rule_id and reason:
            if rule_id.startswith("EX-"):
                report.excluded = True
                report.exclusion_rule_id = rule_id
                report.exclusion_reason = reason
            else:
                report.flag_rule_ids.append(rule_id)
                report.flag_reasons.append(reason)
    return exact_duplicate_count, near_count


def _mark_work_items(report: InventoryReport, store: WorkItemStore) -> None:
    items = store.list_items()
    item = items.get(f"{report.report_id}:discover")
    if item is None:
        store.claim(report.report_id, "discover")
        store.complete(report.report_id, "discover")
    elif item.get("status") == WorkStatus.PENDING:
        store.claim(report.report_id, "discover")
        store.complete(report.report_id, "discover")
    elif item.get("status") == WorkStatus.FAILED:
        store.reset(report.report_id, "discover")
        store.claim(report.report_id, "discover")
        store.complete(report.report_id, "discover")
    elif item.get("status") == WorkStatus.IN_PROGRESS:
        store.complete(report.report_id, "discover")
    elif item.get("status") != WorkStatus.DONE:
        raise InvalidTransition("Discovery work item has an unsupported status")


def _update_register(report: InventoryReport, path: Path) -> None:
    if path.exists():
        try:
            current = MigrationRegister.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValidationError, ValueError) as exc:
            raise ValueError("Existing migration register is invalid") from exc
    else:
        current = MigrationRegister()
    entry = next((item for item in current.reports if item.report_id == report.report_id), None)
    if entry is None:
        entry = MigrationRegisterEntry(
            report_id=report.report_id,
            source_report_name=report.source_report_name,
            source_format=report.source_format,
            source_file_hash=report.source_file_hash,
        )
        current.reports.append(entry)
    assessment_stale = (
        entry.source_file_hash != report.source_file_hash or entry.stale or report.stale
    )
    feature_counts = {feature.code: feature.count for feature in report.features}
    entry.source_report_name = report.source_report_name
    entry.source_format = report.source_format
    entry.source_file_hash = report.source_file_hash
    entry.source_relative_path = report.source_relative_path
    entry.source_files = report.source_files
    entry.discovery_status = report.status
    entry.feature_codes = [feature.code for feature in report.features]
    entry.query_count = feature_counts.get("ORA_QUERY", 0) + feature_counts.get(
        "ORA_LIST_OF_VALUES_QUERY", 0
    )
    entry.parameter_count = sum(
        feature_counts.get(code, 0)
        for code in ("ORA_USER_PARAMETER", "ORA_SYSTEM_PARAMETER", "ORA_PARAMETER")
    )
    entry.formula_count = feature_counts.get("ORA_FORMULA_COLUMN", 0)
    entry.group_count = feature_counts.get("ORA_GROUP", 0)
    entry.summary_count = feature_counts.get("ORA_SUMMARY_COLUMN", 0)
    entry.placeholder_count = feature_counts.get("ORA_PLACEHOLDER_COLUMN", 0)
    entry.data_link_count = feature_counts.get("ORA_DATA_LINK", 0)
    entry.trigger_count = sum(value for code, value in feature_counts.items() if "TRIGGER" in code)
    entry.dependencies = report.dependencies
    entry.unsupported_features = sorted(
        {code for code in feature_counts if code in _UNSUPPORTED_FEATURES}
        | {
            "UNKNOWN_XML_ELEMENT"
            for finding in report.findings
            if finding.code == "UNKNOWN_XML_ELEMENT"
        }
    )
    if assessment_stale or entry.assessment_status is None:
        entry.complexity = None
        entry.complexity_score = None
        entry.assessment_status = None
        entry.recommended_target = None
        entry.selected_target = None
        entry.blockers = []
        entry.dashboard_requested = False
        entry.manual_actions_required = [
            finding.message
            for finding in report.findings
            if finding.severity in {"warning", "error"}
        ]
    entry.stale = report.stale
    entry.tool_version = __version__
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(export_json(current) + "\n", encoding="utf-8", newline="\n")
    path.with_suffix(".csv").write_text(export_csv(current), encoding="utf-8", newline="")
    path.with_suffix(".md").write_text(export_markdown(current), encoding="utf-8", newline="\n")


def _read_previous_inventory(path: Path) -> InventoryDocument:
    if not path.exists():
        return InventoryDocument()
    try:
        return InventoryDocument.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValidationError, ValueError) as exc:
        raise ValueError("Existing inventory JSON is invalid") from exc


def discover(
    input_root: Path,
    output_root: Path,
    config: DiscoveryConfig,
    report_ids: list[str] | None = None,
    changed_only: bool = False,
) -> dict[str, Any]:
    """Scan and inventory reports; no database, network or source execution occurs."""
    input_root = input_root.resolve()
    output_root = output_root.resolve()
    files = scan_input(input_root, config)
    extraction = extraction_plan(files, input_root, output_root)
    candidates = _candidate_reports(files)
    inventory_path = output_root / "inventory" / "inventory.json"
    old_inventory = _read_previous_inventory(inventory_path)
    old_by_id = {report.report_id: report for report in old_inventory.reports}
    id_path = output_root / "inventory" / ".discovery-state.json"
    id_state = _read_json(id_path, {"version": 1, "next_id": 1, "reports": {}})
    if id_state.get("version") != 1:
        raise ValueError("Discovery state file has an unsupported version")
    assigned = _assign_ids(candidates, id_state)
    old_state_reports = id_state.get("reports", {})
    if not isinstance(old_state_reports, dict):
        raise ValueError("Discovery state has an invalid report map")
    requested = set(report_ids or [])
    known_ids = set(assigned.values())
    unknown_ids = requested - known_ids
    if unknown_ids:
        raise ValueError("One or more requested report IDs are not in the inventory")

    catalogue = build_catalogue(input_root / "database-schema")
    inventory_findings = list(catalogue.findings)
    for item in files:
        if item.status == "unreadable":
            _add_finding(
                inventory_findings,
                "INPUT_READ_ERROR",
                "An input file could not be read",
                location=SourceLocation(element_path=item.relative_path),
            )
        elif item.file_type == "unsupported":
            _add_finding(
                inventory_findings,
                "UNSUPPORTED_INPUT_FILE",
                "Input file extension is not recognised by the discovery inventory",
                location=SourceLocation(element_path=item.relative_path),
            )
    catalogue_fp = _catalogue_fingerprint(files)
    catalogue_changed = (
        id_state.get("catalogue_fingerprint") is not None
        and id_state.get("catalogue_fingerprint") != catalogue_fp
    )
    results: list[InventoryReport] = []
    crd_documents: dict[str, CommonReportDefinition] = {}
    processed_crd_ids: set[str] = set()
    new_state_reports: dict[str, dict[str, str]] = {}
    for candidate in candidates:
        report_id = assigned[candidate.relative_path]
        old_record = old_state_reports.get(candidate.relative_path, {})
        old_fingerprint = old_record.get("fingerprint") if isinstance(old_record, dict) else None
        fingerprint = _fingerprint(candidate.files)
        previous = old_by_id.get(report_id)
        selected = not requested or report_id in requested
        changed = previous is None or old_fingerprint != fingerprint or catalogue_changed
        if changed_only and not changed:
            selected = False
        if not selected and previous is not None:
            report = previous.model_copy(deep=True)
            fingerprint = old_fingerprint or fingerprint
            crd = None
        else:
            report, fingerprint, crd = _make_report(
                candidate,
                report_id,
                input_root,
                catalogue,
                files,
                previous,
                old_fingerprint,
                config,
            )
        if selected:
            processed_crd_ids.add(report_id)
        if crd is not None and selected:
            crd_documents[report_id] = crd
        results.append(report)
        new_state_reports[candidate.relative_path] = {
            "report_id": report_id,
            "fingerprint": fingerprint,
        }

    exact_count, near_count = _apply_decisions(results, files, config)
    unsupported_path_message = (
        "Source or destination path contains syntax reserved by rwconverter's file-list format; "
        "no extraction command was generated"
    )
    for rejected_path in extraction.rejected_paths:
        location = SourceLocation(element_path=rejected_path)
        matching_reports = [
            report for report in results if rejected_path in report.source_files
        ]
        if matching_reports:
            for report in matching_reports:
                _add_finding(
                    report.findings,
                    "RWCONVERTER_PATH_UNSUPPORTED",
                    unsupported_path_message,
                    location=location,
                )
        else:
            _add_finding(
                inventory_findings,
                "RWCONVERTER_PATH_UNSUPPORTED",
                unsupported_path_message,
                location=location,
            )
    state_store = WorkItemStore(output_root / "migration-reports" / ".migration-state.json")
    names = report_names((report.report_id, report.source_report_name) for report in results)
    for report in results:
        document = crd_documents.get(report.report_id)
        if document is None:
            continue
        try:
            write_crd(document, output_root)
        except OSError:
            raise
        except Exception:
            # The definition does not survive a round trip, for example because it is nested
            # too deeply to write as JSON.
            _mark_analysis_failed(report)
            del crd_documents[report.report_id]
    for report_id in sorted(processed_crd_ids - crd_documents.keys()):
        (output_root / "ir" / f"{report_id}.crd.json").unlink(missing_ok=True)
    for report in results:
        if report.stale:
            state_store.invalidate_report(report.report_id)
        _mark_work_items(report, state_store)
        _update_register(report, output_root / "migration-reports" / "register.json")
        update_consolidated_report(
            report,
            output_root / "migration-reports",
            crd_documents.get(report.report_id),
            business_logic_processed=report.report_id in processed_crd_ids,
            names=names,
        )

    for candidate in candidates:
        record = new_state_reports[candidate.relative_path]
        record["fingerprint"] = _fingerprint(candidate.files)
    id_state.update(
        version=1,
        reports=new_state_reports,
        catalogue_fingerprint=catalogue_fp,
    )
    id_path.parent.mkdir(parents=True, exist_ok=True)
    id_path.write_text(
        json.dumps(id_state, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    report_by_file = {
        source.casefold(): report.report_id for report in results for source in report.source_files
    }
    paired_with: dict[str, str] = {}
    for candidate in candidates:
        if (
            candidate.xml is not None
            and candidate.primary.relative_path != candidate.xml.relative_path
        ):
            paired_with[candidate.primary.relative_path.casefold()] = candidate.xml.relative_path
            paired_with[candidate.xml.relative_path.casefold()] = candidate.primary.relative_path
    file_inventory = []
    for item in files:
        status = item.status
        pair = paired_with.get(item.relative_path.casefold())
        if pair:
            status = (
                "paired_with_xml"
                if item.relative_path.casefold()
                in {
                    path.casefold()
                    for path in report_by_file
                    if Path(path).suffix.casefold() != ".xml"
                }
                else "extracted_xml"
            )
        elif item.file_type == "oracle-reports-xml":
            status = "report_xml"
        file_inventory.append(
            FileInventory(
                relative_path=item.relative_path,
                size_bytes=item.size_bytes,
                sha256=item.sha256,
                file_type=item.file_type,
                status=status,
                report_id=report_by_file.get(item.relative_path.casefold()),
                paired_with=pair,
            )
        )
    inventory = InventoryDocument(
        reports=results,
        files=file_inventory,
        catalogue=catalogue.summary(),
        file_counts=dict(sorted(Counter(item.status for item in files).items())),
        findings=inventory_findings,
    )
    write_inventory_outputs(inventory, output_root)
    extraction_count = write_rwconverter_scripts(files, output_root, input_root, extraction)
    report_statuses = Counter(report.status for report in results)
    code_counts: Counter[str] = Counter()
    finding_count = 0
    for report in results:
        code_counts.update(feature.code for feature in report.features)
        finding_count += len(report.findings)
    return {
        "command": "discover",
        "status": "needs_attention"
        if any(item.status == "unreadable" for item in files)
        or report_statuses["needs_extraction"]
        or report_statuses["invalid_xml"]
        else "ready",
        "counts": {
            "reports_total": len(results),
            "xml_reports": sum(
                candidate.xml is not None
                for candidate in candidates
                if not requested or assigned[candidate.relative_path] in requested
            ),
            "needs_extraction": report_statuses["needs_extraction"],
            "inventory_only": report_statuses["inventory_only"],
            "invalid_xml": report_statuses["invalid_xml"],
            "stale": sum(report.stale for report in results),
            "excluded": sum(report.excluded for report in results),
            "exact_duplicate_groups": exact_count,
            "near_duplicate_pairs": near_count,
            "findings": finding_count + len(inventory_findings),
            "catalogue_objects": catalogue.summary().object_count,
            "catalogue_unresolved": sum(
                len(query.unresolved_tables) for report in results for query in report.queries
            ),
            "files_total": len(files),
            "extraction_script_entries": extraction_count,
        },
        "business_logic": [
            _business_logic_payload(
                report_id,
                crd,
                include_components=report_ids is not None and len(report_ids) == 1,
            )
            for report_id, crd in sorted(crd_documents.items())
        ],
        "feature_codes": sorted(code_counts),
        "report_ids": [report.report_id for report in results],
        "report_names": {report.report_id: names[report.report_id] for report in results},
    }
