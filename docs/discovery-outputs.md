# Discovery outputs

`ora2pbi discover` runs locally after `ora2pbi security verify` passes and both
the database strategy and report target are resolved. It does not call a
database, access the network, execute SQL/PLSQL, run `rwconverter` or produce a
conversion. Assessment, planning and conversion are separate gated commands
described in the [assessment methodology](assessment-methodology.md), the
[migration planning guide](migration-planning.md) and the
[paginated conversion guide](paginated-conversion.md).

## Files written by each step

| Path | Contents |
|---|---|
| `output/README.md` | Rewritten by `discover`, `assess`, `plan` and `convert`: the migration summary, with decisions, progress, one row per report and links to every other Markdown document under `output/` |
| `output/inventory/inventory.json` | Written by `discover`: versioned file inventory, report records, feature census, query dependencies, findings and catalogue totals |
| `output/inventory/inventory.csv` | One row per classified file plus one summary row per report |
| `output/inventory/inventory.md` | Human-readable inventory overview |
| `output/inventory/.discovery-state.json` | Stable report-ID assignment and source fingerprints |
| `output/ir/RPT-nnnn.crd.json` | Written by `discover` for selected XML reports that pass the hardened parser; versioned, loss-aware Common Report Definition |
| `output/assessment/assessment.json` | Written by `assess`: per-report score, band, factor breakdown, target, blockers, dependencies, component counts and assumptions |
| `output/assessment/assessment.csv` and `.md` | Assessment exports for local review |
| `output/migration-plan/plan.json` and `plan.md` | Written by `plan`: migration waves, dependencies and testing requirements |
| `output/paginated-reports/<report-name>.rdl` and `.trace.json` | Written by `convert` for planned reports: the Power BI paginated report and its component trace; see [paginated conversion](paginated-conversion.md) |
| `output/paginated-reports/.generation-manifest.json` | Hashes of generated RDL files, so edited files are kept and a `.proposed.rdl` is written instead |
| `output/powerbi-projects/<report-name>/` and `<report-name>.trace.json` | Written by `convert` for reports that target `interactive` or `both`: the Power BI project (`<report-name>.pbip`, semantic model and report) and its component trace; see [Power BI project conversion](powerbi-project-conversion.md) |
| `output/powerbi-projects/.generation-manifest.json` | Hashes of every generated project file, so an edited project is kept and `<report-name>.proposed/` is written instead |
| `output/migration-reports/register.json` | Canonical register, updated by discovery, assessment and conversion |
| `output/migration-reports/register.csv` and `.md` | Register exports |
| `output/migration-reports/migration-<report-name>.md` | Per-report discovery and business-logic sections in the consolidated report, followed by assessment, conversion and validation sections |
| `output/migration-reports/.migration-state.json` | Per-report, per-step work-item state |
| `output/extraction/rwconverter.sh` and `.ps1` | Customer-run, explicit-file extraction scripts; never executed by the engine |
| `output/extraction/converted/` | Destination directory referenced by generated extraction scripts |

The inventory JSON schema is checked in at
[`schemas/inventory/inventory.schema.json`](../schemas/inventory/inventory.schema.json).
The CRD schema and its loss-aware rules are described in the
[Common Report Definition guide](common-report-definition.md).
Output paths are customer-derived and ignored by Git.

## Status and decisions

Report IDs are assigned once and retained by source-relative path across runs.
They are internal keys in the JSON files and for `--reports`. Every
human-readable output, including `inventory.md`, `assessment.md`, `plan.md`,
`register.md`, the migration reports and the generated report files, uses the
report name instead: the Oracle source file name, with the ID appended only
when two sources share a name. A migration report named after an ID by an
earlier version is renamed the next time it is updated.
SHA-256 hashes are recorded for every readable input file. A changed source is
re-read in the same run and keeps its real status; its `stale` flag is set,
the `stale` count reports it, and its downstream work items return to
`pending`, so assess, plan and convert must run again. The flag clears on the
next discovery that finds no change. `discover` reports `needs_attention` when
any report needs extraction or has invalid XML, or when an input file or folder
cannot be read (`INPUT_READ_ERROR`).
`--changed` reuses unchanged report census while still refreshing inventory
outputs and only writes CRDs for selected, successfully parsed XML reports.
If a selected XML report becomes invalid or no longer has parseable XML, its
previous CRD is removed. `--reports RPT-0001,RPT-0002` selects explicit report
IDs.

Built-in report-name rules assign `EX-001` for backup/copy suffixes, `FL-001`
for test/temporary names and `FL-002` for date-like names. Exact duplicates use
`EX-002`; near-duplicate XML uses `FL-003` and the configured
`near_duplicate_threshold` (default `0.9`). Local `config/discovery.yaml`
overrides must include a reason. An `include` override clears built-in
exclusion/flag decisions for its exact relative path.

Common statuses are `discovered`, `needs_extraction`, `inventory_only` and
`invalid_xml`; inventories from earlier versions can also contain `stale`. `.rep` is always inventory-only. Unknown XML elements,
unresolved tables, missing libraries and external files remain findings. A
report or list-of-values query that the local SQL parser cannot analyse keeps
its status and receives `QUERY_PARSE_UNCERTAIN`; an unparseable DDL file gives
`DDL_PARSE_UNCERTAIN`. Neither stops the discovery run. A report that cannot be
analysed for any other reason gets the `invalid_xml` status and a
`REPORT_ANALYSIS_FAILED` finding, and the other reports are still processed.

Each inventory query lists its `:name` binds in two groups. A bind whose name
identifies exactly one report column is in `bind_column_references` and is
counted as `ORA_BIND_COLUMN_REFERENCE`; every other bind, including unresolved
and ambiguous names, is in `bind_parameters` and is counted as
`ORA_BIND_PARAMETER`. The CRD resolves both to trace IDs, as described in the
[Common Report Definition guide](common-report-definition.md#query-bind-references).

## Agent output

`--format agent` prints the discovery summary as JSON without filtering:
report IDs, aggregate counts, stable feature codes and translation statuses.
Component detail, including CRD trace IDs that embed customer object names,
is listed only when `--reports` names a single report, and is capped at 100
entries with an omitted count. The summary does not include SQL, XML or query
results. Keep full JSON/CSV/Markdown outputs local and access-controlled. See
the
[Common Report Definition](common-report-definition.md#agent-output) for the
payload.
