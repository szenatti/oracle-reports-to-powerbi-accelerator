# Assessment methodology

`ora2pbi assess` scores reports from the local discovery inventory. It does not
execute SQL or PL/SQL, estimate delivery effort, or claim that a report is
convertible. The weights are an initial rubric and must be calibrated against
a few of your own reports before they are treated as predictive.

## Complexity score

Each factor contributes `count × weight`. Every configured factor appears in
each assessable report's scoring breakdown, including factors with a zero
count. The score is a complexity signal, not person-days or a conversion quote.
Weights and the three upper band thresholds are validated from the ignored
`config/assessment.yaml`; start from
[`config/assessment.example.yaml`](../config/assessment.example.yaml). The
JSON Schema is `schemas/config/assessment.schema.json`. A local configuration
must define every factor and all thresholds; missing factors are an error.

| Factor | Initial points per component |
|---|---:|
| Query after the first | 1 |
| Data link | 2 |
| Group-nesting level after the first | 1 |
| Deterministic formula | 0.5 |
| Other or unclassified formula | 3 |
| Group/report-reset summary | 0.5 |
| Page-reset or percent-of-total summary | 2 |
| Placeholder column | 3 |
| Lexical parameter | 3 |
| Parameter-validation trigger | 2 |
| Report-level trigger | 2 |
| Between-pages trigger | 4 |
| Simple format trigger | 1 |
| Complex or unclassified format trigger | 3 |
| Program unit | 1 |
| Attached library | 3 |
| Matrix | 3 |
| Across print direction | 3 |
| Anchor | 3 |
| Chart | 3 |
| Subreport | 2 |
| Drill-through | 2 |
| Distribution or bursting | 4 |

The bands are Low `score ≤ 5`, Medium `5 < score ≤ 15`, High
`15 < score ≤ 30`, and Very high `score > 30`. The ranges are continuous,
because a factor can score half a point. A report containing a blocker is always **Unsupported / redesign**
regardless of its numeric score. Blockers are `SRW.DO_SQL` when it contains
DML, `SRW.USER_EXIT`, host calls, Java imports, OLE objects, and a web layout
without a paper layout.

Reports needing extraction, `.rep` inventory-only reports, invalid XML and
reports with the earlier `stale` status are **not assessable**. The output
names the reason code and does not assign a complexity score, and `assess`
reports `needs_attention` while any report is not assessable. A discovered report with a blocker can still
have a numeric score; the blocker determines its band.

## Census assumptions and limits

The engine uses the static XML census and offline catalogue. A formula is
classified as deterministic (`ORA_FORMULA_SIMPLE`) when the shared formula
analyser accepts its PL/SQL: the formula's inline text or, in Oracle's
documented layout, the program unit named by its `source` attribute. This is
the same analyser and text the Common Report Definition uses, so the codes
agree; the CRD additionally resolves bind references and records a reason
code when a syntactically simple formula cannot be translated automatically.
Other and unclassified formulas receive the conservative 3-point weight. A
summary is classified as page reset only when its `reset` attribute is `page`
and as percent of total when its function contains `percent`; both spellings
are unverified assumptions. An unclassified summary is treated as a
group/report reset and that assumption is recorded. An unclassified format
trigger receives the complex weight. Every anchor is treated as potentially
heavy because the census does not measure layout fidelity. Unknown XML
elements remain manual-review findings.

This census is not a DTD validation, does not prove semantic equivalence, and
does not identify every construct in every Oracle Reports release. Review
unknown elements, ambiguous classifications and unsupported features with a
report owner. Formula and layout classifications should be calibrated on a
sanitised pilot.

## Automation feasibility and dependencies

Automation is shown as counts of Auto, Assisted, Manual and Unsupported
components. It is not collapsed into a percentage. Oracle-retained queries
are Auto. When the strategy names a SQL Server, Azure SQL or Fabric
database, queries are Assisted: their T-SQL versions come from the database
migration done with [oracle-to-tsql](https://github.com/szenatti/oracle-to-tsql).
A query bind to a report column (`ORA_BIND_COLUMN_REFERENCE`) is an implicit
master-detail dependency and is Assisted, like a data link; a parameter bind
(`ORA_BIND_PARAMETER`) is Auto. The complexity score is unchanged: only
`ORA_DATA_LINK` counts as a data link.
Unmapped census components are conservatively Assisted, and unknown XML
elements are Manual. These counts describe how each construct is expected to
convert, not guaranteed conversion outcomes.

Each report also lists:

- Blocker and unsupported feature codes, plus manual-action codes.
- Query count, resolved and unresolved offline catalogue-object counts, and
  queries that need a T-SQL version when the strategy is not
  `oracle-retained`. This toolkit never translates SQL itself.
- Program-unit, formula, trigger and attached-library counts.
- Exact and near duplicates, shared named queries and shared table references.

## Target recommendation

The deterministic rules record one stable reason code per recommendation:

| Signal | Recommendation |
|---|---|
| CSV or extract in the name, whatever the other signals: users open the output as data | `paginated` (`TARGET_EXTRACT_NAME`) |
| Invoice, statement, regulatory, compliance, print or letter name; paper layout, page header/footer/break, print destination, anchor or at least eight fields | `paginated` |
| Executive, dashboard, KPI, analytical, analysis or exploratory name; chart, drill-through, or a summary with at most five fields | `interactive` |
| Both a paginated and an interactive signal | `both` (`TARGET_MIXED_SIGNALS`) |
| No decisive signal | `targets.default` (`TARGET_DEFAULT_INCONCLUSIVE`) |

The field-count cut-offs (five or fewer for a summary signal and eight or more
for a many-column signal) are initial heuristics, not pilot-calibrated
boundaries. They are validated and configurable in `config/assessment.yaml`
under `target_rules`.

The implementation distinguishes an interactive Power BI report from a
Power BI Service dashboard. A dashboard request is an independent per-report
configuration flag; it does not change the report target. Dashboard creation
and visual pinning remain deferred to the Power BI Service phase.

These rules choose the target only when nobody has stated one. The selected
target is the first of these that is set in the ignored
`config/migration.yaml`:

1. the report's entry under `targets.overrides`, which names a report ID and
   explains the reason (`TARGET_OVERRIDE`);
2. `targets.all_reports`, the target stated for every report, set with
   `ora2pbi configure --target` (`TARGET_STATED_FOR_ALL_REPORTS`);
3. the recommendation.

The assessment keeps both the recommendation and the selected target, with
their reason codes. `ora2pbi configure --target auto` returns to the
recommendations.

## Effort

Effort is **not estimated** (`EFFORT_NOT_ESTIMATED`), because no unit-effort
ranges have been calibrated. Do not infer person-days,
automation percentages or delivery commitments from the complexity score or
component counts.
