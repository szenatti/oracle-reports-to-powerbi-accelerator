# Common Report Definition

The Common Report Definition (CRD) is a versioned, target-neutral JSON
intermediate representation between Oracle Reports XML extraction and Power BI
generation. Discovery writes `output/ir/<report-id>.crd.json` after the
hardened XML census succeeds, and `ora2pbi convert` reads only the CRD; see
[paginated conversion](paginated-conversion.md). The engine does not execute report SQL or
PL/SQL, contact a database or send report contents to a model.

## Schema and versioning

CRD v1 is defined by the Pydantic models in `src/ora2pbi/crd/models.py`. Its
generated JSON Schema is
[`schemas/crd/crd.schema.json`](../schemas/crd/crd.schema.json); regenerate
checked-in schemas with `python scripts/generate_schemas.py`. Every persisted
document is validated by the CRD model before writing. The top-level
`crdVersion` is `1.0`. Incompatible shape or meaning changes require a new
version and migration strategy; additive compatible fields may remain within
the current major version.

The model contains report metadata and the source XML hash; page setup;
parameters and static/SQL lists of values; queries and verbatim SQL; table and
column references, resolved bind references, lexical parameters and
offline-catalogue resolutions;
groups, data items, formula/summary/placeholder columns and data links;
program units and attached libraries; triggers; a nested layout tree with
geometry, fonts, colours and format masks; unknown XML; findings; and feature
codes. See the schema for the authoritative field definitions.

## Loss-aware extraction

The converter consumes the same bounded, DTD-rejecting XML parse used by the
discovery census. Entity resolution and network access are disabled. The
configured byte and depth limits apply before the CRD is built.

Elements that Reports Builder writes for its own display or for HTML, XML and
JSP web output are recognised and not reported as unknown: `displayInfo`,
`dataDescriptor`, `dataItemPrivate`, `xmlSettings`, the `reportHtmlEscapes`
family, `webSource`, `reportPrivate`, `reportWebSettings` and `colorPalette`.
Layout properties in `generalLayout`, `textSettings`, `visualSettings` and
`points` are kept as layout nodes, and fonts (`<font face size bold>`),
alignment and line settings are copied into each object's `font` and `colour`
maps. Geometry without a declared unit is in inches, Reports Builder's
default, and a main `section` with `width` and `height` gives the page size.

An unmodelled element is retained in `unknownElements` as serialised XML with
its element path and source line. A corresponding `UNMODELLED_XML_ELEMENT`
finding identifies the gap. Source attributes and source text are retained
where applicable. Unsupported formula, trigger, summary, geometry or
parameter details remain findings with their original source text or XML;
unsupported summaries are never assigned a default function. A successful
parse is not evidence that the source semantics are fully understood.

Queries retain their original SQL verbatim. SQLGlot's Oracle dialect is used
only for local static analysis: query parsing, table/column references, and
mapping selected columns to data items and the offline catalogue. Bind
(`:name`) and lexical (`&name`) references are found in the SQL text after
literals, quoted identifiers and comments are masked, including Oracle
alternative-quote literals such as `q'[it's]'`, so they are recorded even when
SQLGlot cannot parse the query. Lexical parameters such as `&P_FILTER` always
receive a manual-review finding. Parse failures remain in the CRD with a
finding. Any local parser failure, including a tokenizer error such as an
unterminated literal or a malformed number, is recorded this way and never
stops discovery; the parser's error text, which can quote SQL, is discarded.

Set operations (`UNION`, `UNION ALL`, `INTERSECT` and `MINUS`) are analysed:
every branch must select the same number of columns, and the selected column
names come from the first branch, as in Oracle. A query's tables exclude
common table expressions and Oracle system objects such as `DUAL`,
`SYS`-owned objects and `V$` views, so they are never reported as missing
from the customer's catalogue. A name counts as a CTE only inside the `WITH`
clause that defines it, so a nested CTE never hides a database table of the
same name elsewhere in the query.

Columns are resolved in their own `SELECT`: an alias means only what it means
in that `SELECT`, so an alias reused in another `UNION` branch or subquery
does not change it, and a correlated reference is looked up in the enclosing
`SELECT`. A column resolves to a catalogue table (`resolved`), is `derived`
when it is a select-list alias named in `ORDER BY`, a CTE or subquery output,
or an Oracle pseudo-column such as `ROWNUM`, and stays `unresolved` when it
could come from a table the catalogue does not describe. A column such as
`A.CODE` that resolves to different tables in different `SELECT`s, for example
`UNION` branches that reuse an alias, has one `resolved` entry per table. An
inline view without an alias still counts as a source. Only `ambiguous` and
`unresolved` columns make a query's catalogue status partial.

A data item that does not match a selected column by name is mapped through
its Oracle `dataDescriptor` only when the descriptor agrees with the query:
the column at the descriptor's `order` must have the `descriptiveExpression`
as its name, or be an unnamed expression with that text, as an unaliased
`:P_DATE_FROM` is. Otherwise the field keeps the data item's name and
conversion reports `FIELD_NOT_IN_SELECT_LIST`. Oracle
`<comment>` elements, such as a parameter's expected format, are recognised as
notes; XML comments are still kept in `unknownElements`.
Neither SQL nor PL/SQL is executed.

## Formula representation

The deterministic formula subset recognises arithmetic, `NVL`, `DECODE`,
expression-returning `IF`/`CASE`, and a limited set of common `TO_CHAR` masks.
Discovery's census and the CRD apply the same analyser to the same PL/SQL: the
formula's inline text, or else the program unit named by its `source`
attribute, matched case-insensitively. A recognised expression is stored in
`translation.expression` as a small JSON tree. For example:

```json
{
  "node": "format",
  "value": {"node": "systemValue", "name": "sysdate"},
  "mask": "YYYY-MM-DD"
}
```

### Expression nodes

| Node | Fields | Meaning |
|---|---|---|
| `literal` | `valueType` (`string`, `number`, `boolean` or `null`), `value` | A constant; numbers keep their source text |
| `column` | `ref`, `name` | A `:name` reference resolved to a data item or to a formula, summary or placeholder column. `ref` is that column's trace ID; `name` is its declared name |
| `parameter` | `ref`, `name` | A `:name` reference resolved to a user or system parameter, by trace ID |
| `systemValue` | `name`: `sysdate`, `currentDate`, `currentTimestamp` or `systemTimestamp` | `SYSDATE`, `CURRENT_DATE`, `CURRENT_TIMESTAMP` or `SYSTIMESTAMP` |
| `binary` | `operator`, `left`, `right` | `add`, `subtract`, `multiply`, `divide`, `modulo`, `eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `notDistinct`, `and` or `or`. The comparisons follow SQL, so a comparison with NULL is never true; `notDistinct` is `DECODE`'s match, which is also true when both sides are NULL |
| `unary` | `operator` (`negate` or `not`), `operand` | Negation or logical NOT |
| `function` | `name` (`nvl` or `coalesce`), `arguments` | `NVL` or `COALESCE` |
| `case` | `branches` (each `when` and `then`), optional `else` | `CASE`, `DECODE` or the accepted `IF` forms. A `case` without `else` returns NULL, as SQL `CASE` and `DECODE` do |
| `format` | `value`, `mask` | `TO_CHAR` with one of the recognised masks |

Grouping parentheses are not nodes: the tree already encodes precedence.
Bind references are resolved before a CRD is written, so an unresolved
reference never appears as a node. The earlier `field` node no longer exists;
report objects are referenced only with bind syntax.

### When a formula is `auto`

A formula is `auto` only when every condition below holds; otherwise it keeps
its PL/SQL verbatim, has no expression and receives a finding with its reason
code.

1. Its PL/SQL is present.
2. With comments and string literals masked, it contains no SQL, DML,
   transaction control, dynamic SQL, cursor, loop or `SRW` call. The masked
   text is used only for this check and for locating statements; expressions
   are parsed from the original text.
3. It is a bare statement, a `BEGIN … END` block, or `FUNCTION name RETURN
   type IS|AS … BEGIN … END` with an empty declaration section.
4. Its body is exactly `RETURN expr;`, `IF c THEN RETURN a; ELSE RETURN b;
   END IF;` or `IF c THEN RETURN a; END IF; RETURN b;`. `RETURN(expr)` is
   accepted. An `IF` without `ELSE` or a final `RETURN` can end without a
   value, which raises ORA-06503 in Oracle, so it is not `auto`. `ELSIF`,
   loops, assignments and exception handlers are outside the subset.
5. Each expression uses only the nodes above. A bare identifier, such as a
   local variable, a package member or `USER`, is rejected, and so is `TO_CHAR`
   with a third argument, which sets the language or separators.
6. Every `:name` resolves, case-insensitively, to exactly one data item,
   formula, summary or placeholder column, or user or system parameter.
7. Every referenced formula, summary or placeholder column is itself `auto`,
   and the formula is not part of a dependency cycle.
8. It does not add to or subtract from a date. Oracle counts in days, whereas
   Visual Basic and DAX do not, so the result would be wrong without an error.
   A column or parameter is a date when its `datatype` or `oracleDatatype`
   says so.
9. Its body is at most 32,767 characters and its expression tree stays within
   2,000 nodes and 100 levels. `CASE` and `DECODE` repeat their operand in
   every branch, so deeply nested ones would otherwise grow without limit. For
   the same reason a generator leaves a formula manual, with
   `FORMULA_TOO_COMPLEX`, when its RDL or DAX exceeds 32,767 characters.

An empty string literal is stored as `null`, because Oracle treats `''` as
NULL.

Each derived expression records `status` (`auto`, `manual` or `unsupported`)
and, for automatic translations, a stable rule ID such as `F-NVL` or
`F-TO-CHAR`. The status `auto` means only that the expression matched this
restricted parser and its references resolved; it is not a target
implementation or semantic equivalence claim. The RDL, DAX and Power Query
that generators write from these expressions are not part of the CRD.

## Summaries

A summary is `auto` only when its `function` is recognised, its `source`
resolves to exactly one report column, and its `reset` resolves to exactly
one group or to `report`. A source that is a formula, summary or placeholder
column must itself be `auto`. A `page` reset or a percent-of-total function
gives `manual`. An unknown or missing function gives `unsupported` and is never
defaulted to a sum. The resolved column is stored in `sourceRef`; `resetRef`
holds the group's trace ID or the keyword `report` or `page`. The raw `source`
and `reset` values remain in `source`, `reset` and `sourceAttributes`.

Oracle's documented examples show only `function="sum"`. The spellings
`count`, `avg`, `average`, `min`, `max`, `first` and `last` are unverified
assumptions, as is treating any function containing `percent` as percent of
total.

## Reference resolution

Oracle Reports column names are unique across the data model; when a second
query selects an existing name, Oracle defaults the new column to a numbered
name such as `DEPARTMENT_ID1`. Bind names are matched case-insensitively
against data items, formula, summary and placeholder columns, and user and
system parameters. A name declared more than once is reported as
`DUPLICATE_COLUMN_NAME`, or `DUPLICATE_PARAMETER_NAME` when a parameter is
involved, and every reference to it is ambiguous.

Data links store trace IDs in `parentGroup`, `parentColumn`, `childQuery` and
`childColumn`; the source names stay in `sourceAttributes`. A named parent
column must belong to the parent group's query, and a named child column to
the child query. Group-level links may omit both columns. Each reference that
does not identify exactly one object of the expected kind is set to null and
receives a `DATA_LINK_*_UNRESOLVED` or `DATA_LINK_*_AMBIGUOUS` finding.

Data items are matched to select-list names by exact, case-insensitive name.
Oracle's numbering of an unaliased duplicate select-list name is not inferred,
so `selectColumnRef` stays null in that case; the synthetic fixtures alias such
columns explicitly. Oracle's rules on which groups a formula or summary may
reference, or which columns a query may bind, are not validated.

### Query bind references

A `:name` bind in query SQL names a user or system parameter or a report
column. A child query can bind to a column selected by a parent query instead
of using a column-to-column data link
([Oracle Reports Builder help, §2.3.4.1 and §2.3.5](https://docs.oracle.com/cd/E12839_01/bi.1111/b32122/orbr_concepts2003.htm)).
Every query, including each list-of-values query, lists each distinct bind in
`bindReferences`, sorted by name, using the matching rules above:

| Field | Meaning |
|---|---|
| `name` | The bind name, upper-cased, without the colon |
| `status` | `resolved`, `ambiguous` (the name is declared more than once) or `unresolved` |
| `kind` | `parameter` or `column` when resolved; otherwise null |
| `ref` | The trace ID of the parameter or column when resolved; otherwise null |
| `queryRef` | For a column, the trace ID of the query whose group contains it; null for a parameter, a report-level column, or an unresolved or ambiguous bind |

A bind to a column is an implicit dependency on that column's query, such as a
master-detail relationship, and must never be generated as a report parameter.
A resolved parameter bind needs no finding; every other bind receives one,
carrying the query's trace ID:

| Code | Meaning |
|---|---|
| `QUERY_BIND_COLUMN_REFERENCE` | The bind names a column of another query or a report-level column |
| `QUERY_BIND_SAME_QUERY_COLUMN` | The bind names a column of the same query |
| `QUERY_BIND_UNRESOLVED` | The bind matches no report column or parameter |
| `QUERY_BIND_AMBIGUOUS` | The bind matches a name declared more than once |

## Reason codes

| Code | Status | Meaning |
|---|---|---|
| `FORMULA_SOURCE_MISSING` | manual | No PL/SQL text, or an empty body |
| `FORMULA_SIDE_EFFECT_OR_SQL` | unsupported | SQL, DML, transaction control, dynamic SQL, a cursor, a loop or an `SRW` call |
| `FORMULA_DECLARATIONS_UNSUPPORTED` | manual | A non-empty declaration section |
| `FORMULA_CONTROL_FLOW_UNSUPPORTED` | manual | A body other than the accepted forms |
| `FORMULA_IF_WITHOUT_ELSE` | manual | `IF … RETURN` with neither `ELSE` nor a final `RETURN` |
| `FORMULA_EXPRESSION_UNSUPPORTED` | manual | An operator, function, mask or literal outside the subset |
| `FORMULA_DATE_ARITHMETIC_UNSUPPORTED` | manual | Adds to or subtracts from a date |
| `FORMULA_TOO_COMPLEX` | manual | Longer or more deeply nested than the limits above |
| `FORMULA_IDENTIFIER_UNSUPPORTED` | manual | A bare identifier instead of a bind reference |
| `FORMULA_REFERENCE_UNRESOLVED` | manual | A bind name that matches no column or parameter |
| `FORMULA_REFERENCE_AMBIGUOUS` | manual | A bind name declared more than once |
| `FORMULA_DEPENDENCY_NOT_AUTO` | manual | A referenced derived column is not `auto` |
| `FORMULA_DEPENDENCY_CYCLE` | manual | The formula is part of a circular dependency |
| `UNKNOWN_SUMMARY_FUNCTION` | unsupported | A missing or unrecognised summary function |
| `SUMMARY_PERCENT_OF_TOTAL_UNSUPPORTED` | manual | A percent-of-total summary |
| `SUMMARY_PAGE_RESET_UNSUPPORTED` | manual | A summary reset at `page` |
| `SUMMARY_SOURCE_UNRESOLVED`, `SUMMARY_SOURCE_AMBIGUOUS` | manual | The source does not identify exactly one column |
| `SUMMARY_RESET_UNRESOLVED`, `SUMMARY_RESET_AMBIGUOUS` | manual | The reset does not identify exactly one group, `report` or `page` |
| `SUMMARY_DEPENDENCY_NOT_AUTO`, `SUMMARY_DEPENDENCY_CYCLE` | manual | The source column is not `auto`, or is circular |
| `PLACEHOLDER_REQUIRES_REDEVELOPMENT` | manual | Every placeholder column |

A summary with several problems records the first in the order above as its
`reasonCode` and receives a finding for each. Duplicate names, unresolved
data-link references and query bind references are findings only.

## Feature codes and statuses

Every census feature is recorded in `features` with its trace ID and status.
`ORA_FORMULA_SIMPLE` means the formula is inside the syntactic subset;
`ORA_FORMULA_COMPLEX` means it is not. Because references are resolved only in
the CRD, an `ORA_FORMULA_SIMPLE` formula can still be `manual`, for example
when a bind name does not resolve. A feature code never raises a column's
status. `ORA_FORMULA_COLUMN`, `ORA_SUMMARY_COLUMN`, `ORA_PLACEHOLDER_COLUMN`,
`ORA_FORMULA_SIMPLE` and `ORA_SUMMARY_REGULAR` take the linked column's status.
Every other code, including `ORA_FORMULA_COMPLEX`, `ORA_SUMMARY_PAGE_RESET`
and `ORA_SUMMARY_PERCENT_TOTAL`, is `manual`, or `unsupported` when the code or
the linked column is, and is never `auto`. A feature linked to a formula,
summary or placeholder column carries that column's `reasonCode` whenever its
status is not `auto`.

Each query bind is one feature traced to the query that contains it:
`ORA_BIND_COLUMN_REFERENCE` when its name identifies exactly one report column,
and `ORA_BIND_PARAMETER` otherwise, including unresolved and ambiguous binds.
Discovery's census applies the same rule, so its counts match the CRD's
`bindReferences`.

## Agent output

`ora2pbi discover --format agent` summarises the CRDs written in that run under
`business_logic`, without filtering. Per report it gives the report ID,
counts by status and counts by feature code and status. When `--reports` names
exactly one report, up to 100 components follow, each with a `component_ref`
such as `RPT-0007:C0012` (the one-based position in the CRD's `features`
array), a feature code, a status and the CRD trace ID, plus the number
omitted. Trace IDs embed query, group, column, formula and frame names, which
are C1 customer metadata. The summary contains no SQL or PL/SQL.

The JSON keys are `component_ref`, `feature_code`, `status`, `trace_id` and
`omitted_components`. Counts alone are returned by default so that the payload
stays bounded for large portfolios.

## Traceability and deterministic output

Each modelled component and finding has a trace ID or source location. Trace
IDs combine the report ID with named XML ancestors and deterministic sibling
ordinals where names repeat, for example `RPT-0007:G_LINES/CF_TAX`. XML paths
and line numbers provide the source location. CRD JSON is serialised with
stable key ordering, indentation and a final newline; identical source,
catalogue and configuration produce byte-identical CRDs.

Discovery honours `--reports` and `--changed`: only selected XML reports
successfully parsed in that run are written. If a selected report no longer
parses, its previously generated CRD is removed so stale content is not
presented as current. Inventory and assessment contracts remain separate from
the CRD.

## Verification limits

Oracle Reports XML structures for data models, groups, parameters, triggers,
libraries and customisation are based on Oracle's 12c XML documentation:
[XML overview](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_xml.htm),
[data model, links, groups, formulas, parameters and program units](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_xml003.htm),
and [customisation, report triggers and hyperlinks](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_xml002.htm).
SQL parsing uses the local [SQLGlot Oracle dialect](https://sqlglot.com/).

Geometry without a unit is read as inches, Reports Builder's default, as in the
Reports 12c exports the toolkit has been run on. The page and layout unit
attributes for other units have not been verified against exported reports; a
value with a unit that is not recognised stays unset, the source XML is
retained and a finding is recorded.
Normalised values are rounded to six decimal places, so 1.27 cm is stored as
0.5 inches; the original attribute values are kept unchanged. Recognised
Oracle Reports 12c documentation does not establish complete coverage of every
product version or XML construct. The spellings this conversion relies on for
formulas, summaries, references and units are:

| XML spelling read by the converter | Basis |
|---|---|
| `<formula name source datatype>`, with `source` naming a program unit whose name may differ in case | Documented example |
| `<programUnits><function name returnType><textSource>` | Documented example |
| `:name` bind references to columns inside formula PL/SQL | Documented example |
| `:name` bind references to parameters and columns in query SQL, including a child query's bind to a parent query's column | Documented in the [Reports Builder help](https://docs.oracle.com/cd/E12839_01/bi.1111/b32122/orbr_concepts2003.htm) |
| `<summary name function reset compute>` with `function="sum"`, `reset="report"` and `compute="report"` | Documented example |
| `<link name parentGroup parentColumn childQuery childColumn condition sqlClause>` | Documented DTD and example |
| Numbered default column names such as `DEPARTMENT_ID1` | Documented example |
| `<parameter name datatype initialValue validationTrigger>` with `<listOfValues restrictToList><selectStatement>` | Documented DTD and example |
| Summary `source` naming the summarised column | Assumed; Oracle's summary example omits it |
| Summary functions other than `sum`, and percent of total as any function containing `percent` | Assumed |
| `reset` naming a group, `reset="page"`, and `resetAt` as an alternative attribute | Assumed |
| `<userParameter>` and `<systemParameter>` elements | Assumed |
| Page and layout unit attributes (`unit`, `units`, `measurementUnit`) and margin and geometry attributes | Assumed |

All CRD fixtures and golden tests are synthetic and based on documented
examples. The parser has also been run on a pilot set of real Reports 12c
exports. Exports from other releases have not been tested, so review the
findings of the first reports you convert from one.
