# Migration planning

`ora2pbi plan` creates a deterministic, local migration plan from the complete
discovery inventory and assessment. Run discovery and an unfiltered assessment
first; `plan` stops if they are missing, invalid or cover different report
sets. Planning is not conversion and does not execute report code or connect
to a database.

## Plan contents

The machine-readable `output/migration-plan/plan.json` is validated against
[`schemas/planning/plan.schema.json`](../schemas/planning/plan.schema.json).
`plan.md` is the customer-review copy and lists reports by name, the Oracle
source file name; `plan.json` keys them by report ID. Together, they record:

- Ordered migration waves, report dependencies and recommended execution
  order.
- Quick wins, high-risk reports, reports needing business clarification,
  consolidation candidates, and reports requiring manual redevelopment.
- Shared semantic-model candidates derived from shared named queries or table
  references.
- Testing requirements for L0 structural, L1 compatibility/completeness, L2
  query, L3 data reconciliation, L4 rendered output and L5 owner acceptance.
- Outstanding decisions and the source hashes covered by the plan.

Wave 1 contains assessable Low reports without blockers; Wave 2 contains
supported Low or Medium reports; Wave 3 contains High, Very high or
Unsupported / redesign reports. Unassessable and excluded reports are not
assigned a wave. Dependencies take precedence in execution order; a cycle is
reported in the dependency list and is broken deterministically for ordering.

Effort is not estimated, because no effort model has been calibrated.
The plan does not create Power BI Service dashboards; it records dashboard
requests for the later service-level workflow.

## Review and conversion

Review the local plan and resolve the business and database decisions with
the relevant owners before converting. There is no approval step:
`ora2pbi convert` converts the reports in the current plan, or those named
with `--reports`.

`ora2pbi status --format agent` reports whether the plan is current.
Conversion stops with `PLAN_MISSING`, `PLAN_INVALID` or `PLAN_SOURCE_CHANGED`
when there is no plan, it cannot be read, or a covered source has changed
since discovery; rerun discovery, assessment and planning. An
`output/migration-plan/approval.json` left by an earlier version is ignored.
See [paginated conversion](paginated-conversion.md).
