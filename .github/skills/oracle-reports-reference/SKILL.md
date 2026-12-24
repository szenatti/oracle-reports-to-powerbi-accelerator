---
name: oracle-reports-reference
description: Explain the outputs of discover, assess, plan and convert (inventory, Common Report Definition, complexity scores, target recommendations, migration plan, paginated reports and Power BI projects) and the Oracle Reports XML constructs the engine recognises.
---

# Oracle Reports to Power BI reference

Use the engine's `--format agent` output. You may read the files in `input/`
and `output/`. To run a step, ask the `migration-orchestrator` agent or follow the
[user guide](../../../docs/user-guide.md).

Start with `output/README.md`, the migration summary that the engine rewrites
after every discover, assess, plan and convert run. It shows the progress of
each step and every report by name, and links to the inventory, assessment,
plan, register, migration reports, paginated reports and Power BI projects.

## Where the explanations are

| Question | Read |
| --- | --- |
| What discovery writes and how to review the inventory | [Discovery outputs](../../../docs/discovery-outputs.md) |
| The Common Report Definition and its translation statuses | [Common Report Definition](../../../docs/common-report-definition.md) |
| Scores, bands, blockers and target reason codes | [Assessment methodology](../../../docs/assessment-methodology.md) |
| The plan and its waves | [Migration planning](../../../docs/migration-planning.md) |
| What conversion produces, its checks and findings | [Paginated conversion](../../../docs/paginated-conversion.md) |
| The interactive target: semantic model, report page, checks and findings | [Power BI project conversion](../../../docs/powerbi-project-conversion.md) |
| Extracting XML from RDF, REX, PLL and JSP files | [RDF extraction](../../../docs/rdf-extraction.md) |
| Exporting the offline database catalogue | [Database schema export](../../../docs/database-schema-export.md) |

## Points to get right

- Oracle Forms and Reports (12c or 14.1.2; an older release through
  `ORA2PBI_RWCONVERTER`) is the first prerequisite for `.rdf`, `.rex`,
  `.pll` and `.jsp` sources: only its `rwconverter` produces their XML, and it
  cannot be packaged in the repository. See
  [Install Oracle Forms and Reports first](../../../docs/rdf-extraction.md#install-oracle-forms-and-reports-first).
- The toolkit migrates reports, not databases. The database strategy names
  the database the reports will read: `oracle-retained` keeps the Oracle SQL
  as written; the SQL Server strategies assume the database was migrated
  with [oracle-to-tsql](https://github.com/szenatti/oracle-to-tsql), and
  generating reports for them is not available yet
  (`DATABASE_HANDOFF_REQUIRED`). Point database migration requests there.
- `input/oracle-reports/` needs at least one report. The database export in
  `input/database-schema/` is optional: without it the generated reports are
  identical, but table and column references are `unavailable` instead of
  checked, and `output/README.md` lists "Database catalogue is empty".
- Discovery parses XML with DTD loading, entity resolution and network access
  disabled, and never executes embedded SQL or PL/SQL. A successful parse is
  not proof of semantic equivalence.
- The Common Report Definition (`output/ir/<report-id>.crd.json`) keeps SQL and
  PL/SQL verbatim and records each component's translation status (`auto`,
  `manual` or `unsupported`) and findings; it is not converted output.
- Refer to reports by name, the Oracle source file name, never by their
  `RPT-nnnn` ID. Agent output maps IDs to names in `report_names`; generated
  files are `<report-name>.rdl`, `<report-name>/<report-name>.pbip`,
  `<report-name>.trace.json` and `migration-<report-name>.md`, and Markdown and logs show names. IDs remain
  keys in JSON files, in `output/ir/<report-id>.crd.json` and for `--reports`.
- CRD trace IDs embed customer object names. Agent output includes them when
  `--reports` names a single report.
- `stale` in discovery means the source changed and was re-read; the report
  keeps its real status, and assess, plan and convert must run again. Phase
  summaries report `needs_attention` when reports need extraction, are invalid
  or cannot be assessed, and `output/README.md` lists them under "Needs
  attention".
- Report-level formulas whose PL/SQL is one `RETURN <expression>;` over user
  parameters become hidden report parameters evaluated by Oracle with
  `SELECT <expression> FROM DUAL`; query binds and page headers and footers
  read them. `UNION ALL` queries are analysed, CTEs and `DUAL` are not
  database dependencies, and exported DDL is read statement by statement when
  it does not parse as a whole.
- The assessment weights are an initial rubric that needs pilot calibration.
  The score is not estimated effort, and Auto, Assisted, Manual and Unsupported
  values are component counts, not percentages.
- `ora2pbi plan` needs a complete discovery and assessment. There is no
  approval step; a plan stops being current when a covered source changes.
- `ora2pbi convert` writes the outputs of each report's planned target:
  RDL for `paginated`, a Power BI project for `interactive`, and both for
  `both`. The project's import tables run the original Oracle SQL with
  parameters written in as literals at refresh, so values are set in the
  semantic model, not with slicers (`PARAMETER_SET_AT_REFRESH`);
  Oracle-evaluated formulas run in `SELECT ... FROM DUAL` within the same
  query; safe formulas become DAX calculated columns and summaries become
  measures; the report page is table-first. Its checks include Microsoft's
  published PBIR schemas when `scripts/setup/fetch_pbir_schemas.py` has run.
  The target is chosen per report by the assessment, `paginated` when
  inconclusive, unless the user's request states one, which then applies to
  every report (`targets.all_reports`); `targets.overrides` wins for its own
  report. Step 0 decisions are
  never asked: the request wins, otherwise `ora2pbi configure --defaults`
  applies `oracle-retained`, the assessment's targets, the computer's language (else
  `en-US`) and `letter`; see the user guide's "Stating decisions in your
  request". For Reports
  12c exports the layout follows the Oracle positions, column widths, fonts,
  alignment, format masks, borders, page size and margin objects, vertical
  offsets within a row, elasticity, multi-line headings, one record per page,
  Page Protect and objects printed on all pages; it does not reproduce
  vertical lines inside repeating frames or anchors. `conversion.language` and
  `conversion.default_page_size` set the report language and the size for
  reports without one. Oracle Reports XML has no language setting, and the
  export omits a page size left at Oracle's 8.5 by 11 inch default, which
  `letter` reproduces. A report whose layout shows almost no query columns is
  flagged `LAYOUT_LOOKS_LIKE_DATA_EXTRACT`, one with `CSV` or `EXTRACT` in its
  name `NAME_LOOKS_LIKE_DATA_EXTRACT`, and the `data-extract` profile
  under `conversion.profiles` converts it as a CSV-style export, widening the
  page so that every column fits. Its L0 and L1
  checks are static: they do not run queries, compare data or render pages, so
  they do not validate behaviour.

## Oracle Reports XML constructs

The discovery census recognises XML reports rooted at `report`, data sources
and SQL selects, groups and data items, formulas, summaries, placeholders, data
links, user and system parameters, lists of values, local program units,
attached libraries, trigger attributes, and common paper-layout objects.
Feature codes and source locations are stored in the local inventory.

Queries are parsed locally with SQLGlot's Oracle dialect to list table
references, bind parameters (`:P_NAME`) and lexical parameters (`&P_WHERE`).
A bind whose name identifies a report column rather than a parameter, such as
a detail query's bind to a parent query's column, is counted as
`ORA_BIND_COLUMN_REFERENCE` instead of `ORA_BIND_PARAMETER`. Lexical
parameters are always findings for manual security and semantics review. A
successful parse is not proof of correctness. Unknown elements are recorded
with their XML path and line rather than silently discarded.

The census recognises documented Oracle Reports 12c XML structures, but it does
not validate against Oracle's DTD or claim complete coverage of every product
version. XML variants outside the known element set appear as
`UNKNOWN_XML_ELEMENT` findings.

## Source extraction

RDF, REX, PLL and JSP files must be converted to XML with Oracle's
`rwconverter`, by the customer or by the migration orchestrator running the
generated script; discovery only generates the explicit commands, and
`.rep` files remain inventory-only. The generated extraction script uses the
`STYPE` values documented in Oracle Reports 12c command-line reference A.8.19.
Oracle's A.8.13 `SOURCE` entry says wildcards are invalid for file-based inputs
and list syntax uses parentheses and commas. Discovery emits one explicit
source per command and records a finding instead of generating commands for
paths containing those delimiters. Use the licensed, configured Reports Tools
component and never put credentials in the generated scripts. The scripts
check every output and exit non-zero when any source fails; on Windows,
`scripts/extraction/new-rwconverter-wrapper.ps1` creates the batch-mode
converter they need. Oracle software cannot be packaged in the repository.

- [Oracle Reports 12c SOURCE and STYPE keywords (A.8.13 and A.8.19)](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_cla008.htm)
- [Oracle Reports 12c Reports shell scripts and batch files](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_adminem001.htm)
- [Oracle Reports 12c converting attached PL/SQL libraries](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_cla002.htm)

## Oracle sources

- [Oracle Reports XML overview](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_xml.htm)
- [Oracle Reports XML data models, links, groups, formulas, parameters and program units](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_xml003.htm)
- [Oracle Reports XML customisation, report triggers and hyperlinks](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_xml002.htm)
- [Oracle Reports command-line keywords: BATCH](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_cla005.htm)
- [Oracle Reports command-line keyword: DTYPE](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_cla006.htm)
- [Oracle Reports command-line keyword: OVERWRITE](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_cla007.htm)
- [Oracle Reports XML DTD installation location](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_xml.htm)
