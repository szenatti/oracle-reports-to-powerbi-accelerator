# Paginated conversion

`ora2pbi convert` turns each planned report into a Power BI paginated report:
an RDL file in the 2016/01 report definition format that Power BI Report
Builder opens and saves. This page explains what is converted, how the layout
is built, and how to read the checks and findings. For the commands, see the
[user guide](user-guide.md). Reports that target `interactive` or `both` also
become a Power BI project; see
[Power BI project conversion](powerbi-project-conversion.md).

## When a report is converted

A report is converted when all of these hold:

- the current migration plan includes it, and no covered source has changed
  since planning;
- the plan selects the `paginated` or `both` target for it, does not exclude
  it, and could assess it;
- its Common Report Definition (CRD) in `output/ir/` matches the planned
  source file;
- the plan's database strategy is `oracle-retained` or `offline-assessment`,
  and the configured strategy has not changed since the plan was made.
  Reports for a SQL Server database are not generated yet; see
  [Databases](../README.md#databases).

Other reports are skipped with a reason code. Conversion reads only the CRD; it
never runs SQL, connects to a database or sends content anywhere. An identical
CRD always produces a byte-identical RDL file.

Each report's files are named after its Oracle source file, so
`SALES_SUMMARY.xml` or `SALES_SUMMARY.rdf` becomes `SALES_SUMMARY.rdl`. When two reports
share a file name, for example in different folders, the report ID is appended,
as in `DAILY_RPT-0002.rdl`, so neither overwrites the other. The same name is
used for the migration report, `migration-<report-name>.md`, the trace's
`report_name`, the RDL description, and every report reference in Markdown.

Beside each RDL file, conversion writes `<report-name>.trace.json`. It maps every
CRD component to its status, the RDL elements it became and its finding codes,
and records the hashes of the CRD and the RDL file, the findings and the static
check results. Its format is defined by
[`trace.schema.json`](../schemas/conversion/trace.schema.json).

## What maps to what

| Oracle Reports | Power BI paginated report | Status |
| --- | --- | --- |
| Query | Dataset on the embedded `OracleSource` data source, with the SQL kept exactly as written | Auto |
| Bind `:P_X` to a user parameter | Report parameter, passed as the query parameter `:P_X` | Auto |
| Bind to a report-level formula that returns one expression of parameters, such as `CF_PERIOD_START` | Hidden report parameter whose default Oracle computes with the formula's own expression in `SELECT <expression> AS ORA2PBI_VALUE FROM DUAL`; the query keeps its SQL and reads the parameter | Auto |
| Bind to another query's column (master-detail) | Query parameter with no value, and a finding | Manual |
| Lexical parameter `&P_X` | Kept verbatim; the query does not run until it is redesigned | Manual |
| User parameter | Report parameter: number becomes Float, character String, date DateTime; numeric and text initial values become defaults | Auto |
| Static list of values | Available values with labels | Auto |
| List of values from a query | A dataset; its first column is the value and its second the label | Auto |
| System parameter, such as `DESTYPE` | Not converted; use Power BI export and subscriptions | Manual |
| Parameter validation trigger | Not converted | Manual |
| Break group | Table row group on the break columns, sorted ascending; the lowest group gives the detail rows | Auto |
| Formula in the deterministic subset | Calculated field | Auto |
| Running total `nvl(:CF_X, 0) + :COLUMN` in the lowest group | `RunningValue(Fields!COLUMN.Value, Sum, "dataset")` in the group's rows | Auto |
| Other formula | `[Manual: name]` placeholder; the PL/SQL stays in the CRD | Manual or Unsupported |
| Summary shown at its reset group | `Sum(…, "group")`, or `Count`, `Avg`, `Min`, `Max`, `First`, `Last` | Auto |
| Summary shown below its reset group | `RunningValue(…)`, as Oracle prints it | Auto |
| Summary shown above its reset group, unknown function or summary of a summary | Placeholder | Manual or Unsupported |
| Placeholder column | Placeholder | Manual |
| Data link between queries | Each query becomes its own dataset; the link is not converted | Manual |
| Format, report and between-pages triggers | Not converted | Manual; between-pages is Unsupported |
| Page number, total pages and current date in a page header or footer | `Globals!PageNumber`, `Globals!TotalPages`, `Globals!ExecutionTime` | Auto |
| Parameter or Oracle-evaluated formula, such as a date range or `CF_PRINTED_BY`, in a page header or footer | `Parameters!NAME.Value` | Auto |
| Other report data in a page header or footer | Placeholder | Manual |
| Format mask | .NET format string; approximations are flagged | Auto |
| Font, size, weight, style and named colour | Text style; Helvetica, Courier and Times become Arial, Courier New and Times New Roman | Auto |
| Field alignment and text justification | Paragraph alignment (left, right or centre) | Auto |
| Line pattern, colour and width on a field or text | Cell border | Auto |
| Horizontal line in a frame | Border on the cells it spans, above or below the nearest row | Auto |
| Text, fields and lines in the margin | Page header or footer items at their positions; `&<PageNumber>` and `&<TotalPages>` in text become page expressions | Auto |
| Parameter or Oracle-evaluated formula named in text, such as `&P_REGION` or `&<P_REGION>` | Its value, joined to the text | Auto |
| Other field named in text, such as `Dear &<CUSTOMER_NAME>` | `[Manual: name]` inside the text | Manual |
| Text, fields and lines in the body outside every frame | Positioned items; report-level summaries, parameters and the current date are converted | Auto or Manual |
| Images, rectangles, charts, anchors and page breaks | Not converted | Manual |
| Unrecognised XML | Not converted | Manual |
| Page size, orientation and margins | Page settings from the main section and body; US Letter and 0.5 inch margins when they are missing | Auto |

`SYSDATE` becomes the report server's execution time, which is UTC in the
Power BI service. Inside an Oracle-evaluated formula, `SYSDATE` stays Oracle's
database clock, as in the source report.

An Oracle-evaluated formula is a report-level formula whose PL/SQL is a single
`RETURN <expression>;` that reads only user parameters and contains no query.
The expression is cut from the original PL/SQL, so its literals are kept
exactly, and a formula with a literal or comment outside the `RETURN`
expression is left manual rather than guessed. It runs as written, so Oracle date masks, `NVL` defaults such as the previous
month, `LAST_DAY` and NULL handling are unchanged. When the expression calls a
database function, such as a package function that looks up a user name,
`FORMULA_CALLS_DATABASE_FUNCTION` reminds you that the report's database
account needs execute permission on it. Formulas with control flow,
assignments or queries stay manual.

## How the layout is built

Each report query that the layout shows becomes one table.

- **Positioned (Reports 12c exports).** When every field and text object has
  a position and size, which `rwconverter` exports always include, the table
  follows them. Columns start and end where the Oracle objects do, so their
  widths match, and an object wider than one column spans several. Objects in
  a frame are split into rows by their vertical position, and each row is as
  tall as the gap to the next. Text above the outermost repeating frame in its
  enclosing frame becomes heading rows that repeat on each page; objects below
  it become closing rows. Fonts, sizes, weight, alignment, format masks and
  borders are kept. Margin objects go to the page header or footer at their
  positions, and the page size and margins come from the main section and its
  body. Units are inches, Reports Builder's default.
- **Layout-guided.** When at least one repeating frame names a group, the
  table follows the frames. The fields and text in each frame become columns;
  each framed group becomes a group with its own rows; objects that follow a
  nested frame become a footer row after its records; and a line in a frame
  becomes a top border. Queries the layout does not show get a dataset only.
- **Shared frames.** When one enclosing frame holds the repeating frames of
  several queries, each field in it goes only to the table of the query whose
  data it shows, a summary to the table of its source column's query, and
  every text object and line to one table only.
- **Data only.** When a report has no usable layout, every column of each
  query is shown in a grouped table, with group summaries in group footers and
  report totals at the end.

In the layout-guided and data-only modes, positions, sizes and anchors are not
reproduced and column headings use the source column names. In every mode,
anchors and vertical lines inside frames are not reproduced, and an object
that overlaps another in the same row is moved right and flagged with
`LAYOUT_OBJECT_SHIFTED`. Review the layout in Report Builder.

In positioned layouts the conversion also keeps:

- **Vertical offset.** An object lower than the top of its row keeps the gap as
  top padding.
- **Elasticity.** Vertical elasticity `fixed` turns off `CanGrow`; `expand` and
  `variable` turn it on; `contract` and `variable` turn on `CanShrink`.
- **Line breaks.** A heading that Oracle stores as several text segments, such
  as "Job" over "Number", keeps one paragraph per line.
- **Pagination.** A repeating frame with **Maximum Records per Page** set to 1
  starts a new page for each group instance (`PAGE_BREAK_PER_RECORD`); other
  limits are flagged with `PAGE_RECORDS_LIMIT_NOT_CONVERTED`. **Page Protect**
  keeps the group together, and a row with an object printed on all pages
  repeats on each page. The RDL format requires all heading rows above a group
  to repeat, or none, so when one does the others do too
  (`HEADING_ROWS_REPEATED_TOGETHER`).

### Report language and page size

`conversion.language` in `config/migration.yaml` sets each report's language,
which drives number, currency and date formats, for example `en-AU`. When it
is not set, reports use `en-US` and carry `REPORT_LANGUAGE_DEFAULTED`.
`conversion.default_page_size` (`letter` or `a4`) applies only to reports
whose Oracle source sets no page size. The XML export leaves out properties
at their default, and Oracle's default section is 8.5 by 11 inches, so
`letter`, also used when the setting is empty, reproduces it. Set both with
`ora2pbi configure --language en-AU --page-size letter`.

### Data-extract profile

Many Oracle reports run with `DESFORMAT=DELIMITEDDATA`, which exports the data
model, not the paper layout. A report whose name contains `CSV` or `EXTRACT`
as a word carries `NAME_LOOKS_LIKE_DATA_EXTRACT`, and one whose layout shows at
most one of three or more query columns carries
`LAYOUT_LOOKS_LIKE_DATA_EXTRACT`. `output/README.md` lists both under "Needs
attention". Ask the report's users whether they open it as data, compare it
with a CSV that Oracle produced, then choose the profile under
`conversion.profiles`:

```yaml
conversion:
  profiles:
    - report_id: RPT-0007
      profile: data-extract
      reason: Users receive the CSV from Oracle
```

The `data-extract` profile writes one table per query with every column,
ignores the paper layout (`DATA_EXTRACT_PROFILE`), names each CSV and XML
column after its source column with `DataElementName`, and leaves the heading
row out of data exports. When the columns, at one inch each, do not fit the
Oracle page, the page is widened so that they all fit
(`EXTRACT_PAGE_WIDENED`). `faithful`, the default, follows the paper layout.
Recording either profile for a report settles the question, so it is no longer
listed.

## Data source

Every report has one embedded data source named `OracleSource`, with the
`ORACLE` data provider and the placeholder connection
`Data Source="SET_ORACLE_NET_SERVICE_NAME"`. It holds no credentials. Set your
Oracle net service name in Report Builder. After publishing, bind the data
source to an on-premises data gateway with a 64-bit Oracle client.

Query parameters are named as the bind appears in the query, including the
colon, for example `:P_STATUS`, which is Report Builder's rule for Oracle
query parameters.

## Expressions and format masks

Translated formulas use Visual Basic expressions: arithmetic and comparisons,
`AndAlso` and `OrElse`, `IIf(IsNothing(…))` for `NVL` and `COALESCE`, `Switch`
for `DECODE` and `CASE`, and `Format` for `TO_CHAR` with a mask.

- **Empty values in comparisons.** Comparisons keep SQL's rules: a comparison
  with NULL is never true, so every operand that can be empty is tested with
  `IsNothing` first, and `NOT` is applied to the comparisons inside it. `DECODE`
  treats two empty values as equal, so `DECODE(:QTY, NULL, …)` becomes
  `IsNothing(Fields!QTY.Value)`.
- **Empty values in arithmetic.** Oracle returns NULL from arithmetic with
  NULL, whereas report expressions treat a missing value as zero, so such
  formulas carry `FORMULA_NULL_SEMANTICS_REVIEW`. `NVL` around a calculation
  tests each value in it, so its default is used as in Oracle.
- **Dates.** Oracle adds and subtracts dates in days. Report expressions do not,
  so a formula such as `:END_DATE - :START_DATE` becomes a placeholder with
  `FORMULA_DATE_ARITHMETIC_UNSUPPORTED`; rewrite it with `DateDiff` or
  `DateAdd`. A report-level formula evaluated by Oracle is not affected.
- **Report text.** Text from the report is always written as text. Characters
  that end a Visual Basic string, such as curly or full-width quotation marks
  and line breaks, appear as `ChrW(…)`, and text that starts with `=` as `="=…"`.
- **Branches.** Visual Basic evaluates every branch of `IIf` and `Switch`;
  Oracle evaluates only the branch it needs. A formula that divides inside a
  branch, typically to avoid dividing by zero, would fail on every row where
  the divisor is zero, so it becomes a placeholder with
  `FORMULA_CONDITIONAL_DIVISION`. The finding shows the guarded form to use in
  Report Builder. `NVL` and `COALESCE` are treated the same way.
- **Formulas that use other formulas.** If a formula cannot be converted, every
  formula that uses it becomes a placeholder too, with
  `FORMULA_USES_UNCONVERTED_FORMULA`.

| Oracle mask | .NET format | Note |
| --- | --- | --- |
| `999` | `##0` | Zero prints as 0, as in Oracle |
| `FM999G999D00` | `###,###.00` | |
| `0999` | `0000` | |
| `FM999.99` | `###.##` | Approximate: Oracle prints 10 as `10.` |
| `L999D99` | `C2` | Approximate: the report language supplies the currency |
| `99G99` | `##,#0` | Approximate: .NET groups in threes |
| `DD/MM/YYYY` | `dd\/MM\/yyyy` | |
| `FMDD Month YYYY` | `d MMMM yyyy` | |
| `FMDD` | `%d` | `%` stops .NET reading a single letter as a standard format |
| `DD-MON-RR` | `dd-MMM-yy` | Approximate: .NET prints `Jan`, not `JAN` |

Masks outside the supported set leave the value unformatted and raise
`FORMAT_MASK_NOT_CONVERTED`.

## Static checks

| Level | What it checks |
| --- | --- |
| L0 | Well-formed XML read with a safe parser; the 2016/01 namespace; valid, unique names; every data source, dataset, field, parameter and text box reference resolves; every aggregate scope is a containing group, a containing table or a dataset; table rows, columns and cells agree; heading rows above a group repeat together |
| L0 schema | Microsoft's RDL schema, when it has been downloaded (see the [user guide](user-guide.md#2-set-up)) |
| L1 | Power BI service rules: no shared data sources or datasets, custom assemblies or SVG images; external images and subreports flagged; at most 250 data sources and 20 MB; fonts in the list the service supports for PDF export; items within the page width; page header and footer items within the body width; body items that do not overlap; every CRD component in the trace; manual and unsupported components reported as warnings |

Each level is `pass`, `pass_with_warnings`, `fail` or `not_run`. A report that
fails L0 or L1 is marked as failed in the register, but its files are still
written so you can inspect them. The register's validation status stays
`not_run`: the static checks do not run queries, compare data or render pages.
Query, data and rendering checks (L2 to L4) are not available yet.

## Edited files

`output/paginated-reports/.generation-manifest.json` records the hash of each
generated RDL file. If a file has changed since it was generated, conversion
keeps it, writes `<report-name>.proposed.rdl` beside it and reports
`GENERATED_FILE_EDITED` and `files_protected`. Compare the two files and keep
the changes you need. `--accept-overwrite` replaces edited files and removes
the proposed copies.

## Findings

Findings are listed in section 3 of each report's summary with an ID such as
`C-001`, a severity (CRITICAL, WARNING or INFO), the component's trace ID, an
explanation and a mitigation. Warnings also appear as action items. Formula
and summary findings can carry the CRD's own reason code instead; see the
[Common Report Definition](common-report-definition.md).

| Area | Codes |
| --- | --- |
| Data | `DATA_SOURCE_CONNECTION_REQUIRED`, `QUERY_NOT_PARSED`, `LEXICAL_PARAMETER_NOT_CONVERTED`, `QUERY_BIND_COLUMN_NOT_CONVERTED`, `QUERY_BIND_NOT_CONVERTED`, `QUERY_NOT_IN_LAYOUT`, `FIELD_NOT_IN_SELECT_LIST`, `FIELD_FROM_OTHER_QUERY`, `DATA_LINK_NOT_CONVERTED` |
| Parameters | `SYSTEM_PARAMETER_NOT_CONVERTED`, `VALIDATION_TRIGGER_NOT_CONVERTED`, `PARAMETER_DEFAULT_NOT_CONVERTED`, `PARAMETER_LOV_NOT_CONVERTED`, `PARAMETER_LOV_RESTRICTED` |
| Business logic | `FORMULA_NOT_CONVERTED`, `FORMULA_REFERENCES_SUMMARY`, `FORMULA_REFERENCES_PLACEHOLDER`, `FORMULA_CROSS_QUERY_REFERENCE`, `FORMULA_CONDITIONAL_DIVISION`, `FORMULA_USES_UNCONVERTED_FORMULA`, `FORMULA_PARAMETER_NOT_CONVERTED`, `FORMULA_NULL_SEMANTICS_REVIEW`, `FORMULA_DATE_ARITHMETIC_UNSUPPORTED`, `FORMULA_TOO_COMPLEX`, `SYSDATE_AS_EXECUTION_TIME`, `SUMMARY_NOT_CONVERTED`, `SUMMARY_OF_SUMMARY_NOT_CONVERTED`, `SUMMARY_SOURCE_NOT_IN_DATASET`, `SUMMARY_RESET_NOT_IN_TABLE`, `SUMMARY_AS_RUNNING_VALUE`, `SUMMARY_ABOVE_RESET_GROUP`, `FORMULA_EVALUATED_IN_ORACLE`, `FORMULA_CALLS_DATABASE_FUNCTION`, `FORMULA_RUNNING_TOTAL`, `FORMULA_RUNNING_TOTAL_PLACEMENT`, `PLACEHOLDER_NOT_CONVERTED`, `REPORT_TRIGGER_NOT_CONVERTED`, `FORMAT_TRIGGER_NOT_CONVERTED` |
| Layout | `GROUP_HIERARCHY_BRANCHED`, `GROUP_WITHOUT_BREAK_COLUMNS`, `LAYOUT_FRAME_UNRESOLVED`, `LAYOUT_FRAME_DUPLICATE`, `PRINT_DIRECTION_NOT_CONVERTED`, `LINE_AS_BORDER`, `LAYOUT_OBJECT_NOT_CONVERTED`, `LAYOUT_OBJECT_NOT_PLACED`, `FIELD_SOURCE_AMBIGUOUS`, `FIELD_SOURCE_UNRESOLVED`, `TEXT_REFERENCE_NOT_CONVERTED`, `PAGE_NUMBER_IN_BODY`, `PAGE_SECTION_FIELD_NOT_CONVERTED`, `NO_DATA_REGION`, `TABLE_WIDER_THAN_PAGE`, `STYLE_COLOUR_NOT_CONVERTED`, `FORMAT_MASK_NOT_CONVERTED`, `FORMAT_MASK_APPROXIMATED`, `FONT_SUBSTITUTED`, `PAGE_SIZE_DEFAULTED`, `PAGE_MARGINS_DEFAULTED`, `PAGE_MARGINS_TOO_WIDE`, `LAYOUT_OBJECT_SHIFTED`, `HEADING_ROWS_REPEATED_TOGETHER`, `PAGE_BREAK_PER_RECORD`, `PAGE_BREAK_NOT_CONVERTED`, `PAGE_RECORDS_LIMIT_NOT_CONVERTED`, `NAME_LOOKS_LIKE_DATA_EXTRACT`, `LAYOUT_LOOKS_LIKE_DATA_EXTRACT`, `DATA_EXTRACT_PROFILE`, `EXTRACT_PAGE_WIDENED`, `REPORT_LANGUAGE_DEFAULTED` |
| Other | `UNMODELLED_XML_NOT_CONVERTED`, `GENERATED_FILE_EDITED` |

The agent summary reports these reason codes for whole reports:

| Code | Meaning |
| --- | --- |
| `REPORT_EXCLUDED`, `REPORT_NOT_ASSESSABLE`, `REPORT_NOT_IN_PLAN` | The plan excludes the report, it could not be assessed, or it is missing from the plan |
| `CRD_MISSING`, `CRD_INVALID`, `CRD_STALE` | Rerun discover; for a stale CRD also rerun assess and plan |
| `STATIC_CHECKS_FAILED` | The report failed L0 or L1; see section 3.3 of its summary |
| `GENERATION_FAILED` | The generator could not process the report's CRD; no report was written for it |
| `OUTPUT_WRITE_FAILED` | A generated file could not be written, usually because it is open in another program; the other reports are still converted. Close it and convert again |
| `MIGRATION_REPORT_MISSING` | The report's migration summary is missing; rerun discover |
| `PLAN_MISSING`, `PLAN_INVALID`, `PLAN_SOURCE_CHANGED` | There is no current plan, so nothing is converted (exit code 3); rerun discover, assess and plan |
| `PLAN_STRATEGY_CHANGED` | The configured database strategy differs from the plan |
| `DATABASE_HANDOFF_REQUIRED` | The plan's database is SQL Server, Azure SQL or Fabric; reports that read it need the T-SQL versions of their queries from [oracle-to-tsql](https://github.com/szenatti/oracle-to-tsql), which this toolkit cannot use yet |
| `RDL_SCHEMA_NOT_AVAILABLE`, `RDL_SCHEMA_UNREADABLE` | The schema check did not run |

## Known limits

- Master-detail reports become separate tables rather than nested groups,
  subreports or lookups.
- Matrix reports, charts, images and logos, conditional formatting and the
  across print direction are not converted. Branding, accessibility metadata
  and a modernised layout profile are not available yet.
- Oracle groups that the XML lists as siblings are treated as one break
  hierarchy in document order; branched hierarchies are flagged for review.
