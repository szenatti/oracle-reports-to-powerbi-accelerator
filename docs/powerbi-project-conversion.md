# Power BI project conversion

`ora2pbi convert` turns each planned report whose target is `interactive` or
`both` into a Power BI project (PBIP), alongside the paginated report for
`both`. The project has a semantic model in TMDL and a report in the enhanced
report format (PBIR). The design is table-first: it shows the report's data as
tables, matrices, cards and slicers, not the paper layout, which the paginated
report keeps.

## When a report is converted

The plan's target decides the output:

| Target | Output |
| --- | --- |
| `paginated` | `output/paginated-reports/<report-name>.rdl` |
| `interactive` | `output/powerbi-projects/<report-name>/` |
| `both` | Both of the above |

The assessment chooses each report's target, `paginated` when it is
inconclusive, unless your request states one, for example `Migrate my reports
as both paginated and interactive`. A stated target applies to every report,
and an entry under `targets.overrides` in `config/migration.yaml` wins for its
own report; see
[Target recommendation](assessment-methodology.md#target-recommendation).
Reports that are excluded, not assessable or missing from the plan are
skipped, as for paginated reports.

## What is generated

```text
output/powerbi-projects/
├── <report-name>.trace.json           component trace, findings and checks
└── <report-name>/
    ├── <report-name>.pbip             open this file in Power BI Desktop
    ├── <report-name>.SemanticModel/   definition.pbism, definition/*.tmdl
    └── <report-name>.Report/          definition.pbir, definition/ (PBIR)
```

Identical CRDs produce byte-identical projects, and page and visual names are
derived from the report ID, so regenerating a project changes only what
changed in the source.

## Semantic model

| Oracle Reports | Semantic model | Status |
| --- | --- | --- |
| Query | Import table whose Power Query runs the original SQL with `Oracle.Database(OracleServer, [Query = ...])` | Auto |
| Data item | Column, typed from `datatype` or `oracleDatatype` (`number` → decimal number, `date` → date/time, character types → text) | Auto |
| User parameter | Power Query parameter with the Oracle default, and a column of the `Report parameters` table | Auto |
| Bind to a user parameter | The parameter's value is written into the SQL as an Oracle literal when the model refreshes | Auto (`PARAMETER_SET_AT_REFRESH`) |
| Report-level formula that returns one expression of parameters | Evaluated by Oracle with its original expression in `SELECT ... FROM DUAL`, inside the same Power Query, and kept in `Report parameters` | Auto (`FORMULA_EVALUATED_IN_ORACLE`) |
| Query-level formula in the deterministic subset | DAX calculated column | Auto |
| Summary (sum, count, average, minimum, maximum) | DAX measure in the source column's table | Auto |
| Format mask on a displayed field | Column or measure format string | Auto, unless the mask has no safe DAX equivalent |
| Running-total formula, placeholder, trigger, data link | Not converted; flagged | Manual |

There are no credentials in the project. `OracleServer` holds the placeholder
`SET_ORACLE_NET_SERVICE_NAME`; set it to your Oracle net service name.

### Parameters and refresh

The model uses Import storage. When it refreshes, each query runs in Oracle
with the current parameter values written into the SQL as literals: dates as
`TO_DATE('...', 'YYYY-MM-DD HH24:MI:SS')`, text quoted with doubled single
quotes, and numbers in parentheses so that a negative value cannot form an
Oracle comment. Change parameter values in Power BI Desktop under **Transform
data > Edit parameters**, or in the semantic model's settings in the service,
and refresh. Slicers filter the loaded data; they do not change the query.

Oracle names an expression column after its text, which changes when a bind
becomes a literal, so a query with binds restores the select list's column
names by position.

`Oracle.Database` and its `Query` option are documented in the
[Power Query M reference](https://learn.microsoft.com/powerquery-m/oracle-database).
Microsoft does not document parameterised native queries for Oracle, so the
literal form is used.

### DAX rules

Calculated columns follow the same expression subset as the paginated
generator, with DAX's own rules:

- **Empty values.** DAX treats BLANK as equal to zero or an empty string,
  whereas SQL never matches NULL, so every comparison tests `ISBLANK` first.
  `NVL` and `COALESCE` become `COALESCE`.
- **Conditions.** `CASE` and `DECODE` become `SWITCH(TRUE(), ...)`. DAX
  evaluates only the branch it returns, so a guarded division is safe.
- **Remainders.** `MOD` becomes `SIGN(a) * MOD(ABS(a), b)`, because DAX's `MOD`
  takes the divisor's sign and Oracle's the dividend's.
- **Dates.** A formula that adds to or subtracts from a date is not converted
  (`FORMULA_DATE_ARITHMETIC_UNSUPPORTED`), because Oracle counts in days.
- **Report text.** Text from the report is always written as text; line breaks
  in it appear as `UNICHAR(10)`. A name or expression that would still break a
  TMDL line stops that project instead of being written.
- **Formatting.** `TO_CHAR` becomes `FORMAT`, returning BLANK for an empty
  value as Oracle returns NULL. Currency masks are refused, because their
  symbol depends on the culture.
- **Clock.** `SYSDATE` becomes `NOW()`, evaluated when the model refreshes, in
  UTC in the Power BI service (`SYSDATE_AS_REFRESH_TIME`).

A summary that adds or averages a column whose type the export does not give
makes that column a number, because Oracle sums only numbers.

### Model settings

`conversion.language` in `config/migration.yaml` sets the model's culture,
which formats numbers, currency and dates; `en-US` is used when it is not set.
Implicit measures are turned off, so every total is an explicit measure.

## Report

The report has one page, at least 1,280 pixels wide or as wide as the Oracle
page, with:

1. A text box with the report name.
2. A card for each report-level summary and for each Oracle-evaluated value
   that the Oracle layout displays.
3. Slicers on the break columns of the outermost group of each query that
   has nested groups.
4. A matrix for each group that has summaries, with the break columns of that
   group and its parents as rows and the summaries as values.
5. A table for each query with the columns the Oracle layout displays, in
   group and layout order, sorted by the break columns. With the
   `data-extract` profile the table has every column.

The report does not reference a bundled theme: `themeCollection` is empty, so
Power BI applies its default theme. Choose a theme in Power BI Desktop if you
need one.

## Static checks

| Level | What it checks |
| --- | --- |
| L0 | Required files are present; every JSON file parses and declares a published Microsoft schema; the `.pbip` and `definition.pbir` references resolve; TMDL files are indented with tabs, each table has one definition and a partition, and `model.tmdl` refers only to defined tables; every DAX column reference, every field a visual uses and every parameter a Power Query uses is defined; page and visual names match their folders |
| L0 schema | Every JSON file against Microsoft's published schema, when downloaded with `scripts/setup/fetch_pbir_schemas.py` |
| L1 | No credentials in any file; at most 1,000 pages and 1,000 visuals per page; every CRD component in the trace; manual and unsupported components reported as warnings |

The schemas come from the
[microsoft/json-schemas](https://github.com/microsoft/json-schemas) repository,
as the [PBIR documentation](https://learn.microsoft.com/power-bi/developer/projects/projects-report)
describes. They are downloaded to `.ora2pbi/pbir-schemas/`, which Git ignores,
and are not redistributed.

None of these checks opens the project in Power BI Desktop, refreshes data or
renders the page. The register's validation status stays `not_run`.

## Edited projects

`output/powerbi-projects/.generation-manifest.json` records the hash of every
generated file. If any file in a project has been changed, added or removed
since it was generated, conversion keeps the project, writes the new one to
`<report-name>.proposed/` and reports `GENERATED_FILE_EDITED` and
`files_protected`. Power BI Desktop's own local files under `.pbi` folders are
not edits, and a project that has not changed is left as it is, so they are
kept. `--accept-overwrite` replaces edited projects and removes the
proposed copies.

## Findings

Interactive findings appear in the interactive part of section 3 of each
migration report, with IDs such as `P-001`.

| Area | Codes |
| --- | --- |
| Data | `DATA_SOURCE_CONNECTION_REQUIRED`, `QUERY_NOT_PARSED`, `QUERY_COLUMNS_UNKNOWN`, `QUERY_BIND_NOT_CONVERTED`, `QUERY_BIND_COLUMN_NOT_CONVERTED`, `LEXICAL_PARAMETER_NOT_CONVERTED`, `COLUMN_TYPE_ASSUMED`, `FIELD_NOT_IN_SELECT_LIST`, `DATA_LINK_NOT_CONVERTED` |
| Parameters | `PARAMETER_SET_AT_REFRESH`, `PARAMETER_DEFAULT_NOT_CONVERTED`, `PARAMETER_LOV_NOT_CONVERTED`, `SYSTEM_PARAMETER_NOT_CONVERTED`, `VALIDATION_TRIGGER_NOT_CONVERTED` |
| Business logic | `FORMULA_EVALUATED_IN_ORACLE`, `FORMULA_CALLS_DATABASE_FUNCTION`, `FORMULA_NOT_CONVERTED`, `FORMULA_REFERENCES_SUMMARY`, `FORMULA_REFERENCES_PLACEHOLDER`, `FORMULA_CROSS_QUERY_REFERENCE`, `FORMULA_USES_UNCONVERTED_FORMULA`, `FORMULA_NULL_SEMANTICS_REVIEW`, `FORMULA_DATE_ARITHMETIC_UNSUPPORTED`, `FORMULA_TOO_COMPLEX`, `SYSDATE_AS_REFRESH_TIME`, `RUNNING_TOTAL_NOT_CONVERTED`, `SUMMARY_NOT_CONVERTED`, `SUMMARY_OF_SUMMARY_NOT_CONVERTED`, `SUMMARY_SOURCE_NOT_IN_DATASET`, `SUMMARY_SOURCE_NOT_NUMERIC`, `SUMMARY_RESET_NOT_IN_TABLE`, `PLACEHOLDER_NOT_CONVERTED`, `REPORT_TRIGGER_NOT_CONVERTED`, `FORMAT_TRIGGER_NOT_CONVERTED`, `FORMAT_MASK_NOT_CONVERTED` |
| Layout | `PAPER_LAYOUT_NOT_REPRODUCED`, `LAYOUT_OBJECT_NOT_CONVERTED`, `DATA_EXTRACT_PROFILE`, `GROUP_HIERARCHY_BRANCHED` |
| Other | `UNMODELLED_XML_NOT_CONVERTED`, `GENERATED_FILE_EDITED` |

The agent summary adds these report-level reason codes:

| Code | Meaning |
| --- | --- |
| `PROJECT_GENERATION_FAILED` | The generator could not process the report's CRD; no project was written |
| `PROJECT_STATIC_CHECKS_FAILED` | The project failed L0, the schema check or L1 |
| `OUTPUT_WRITE_FAILED` | A project file could not be written, usually because it is open in Power BI Desktop; close it and convert again |
| `PBIR_SCHEMA_NOT_AVAILABLE` | The project schemas are not downloaded, so the schema check did not run |

`--format agent` reports `projects_converted`, `projects_failed` and the
interactive component counts separately from the paginated ones.

## Known limits

- Whether Power BI Desktop accepts an empty `themeCollection` is not
  documented; Microsoft's schema allows it. If Desktop reports a theme
  problem, choose a theme and save.
- DirectQuery, dynamic M query parameters, charts, drill-through,
  relationships for master-detail reports, images and the paper layout are not
  generated.
- Static lists of values become the parameter's suggested values; lists from
  a query are not converted.
