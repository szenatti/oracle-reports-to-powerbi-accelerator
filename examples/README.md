# Synthetic examples only

This directory holds reviewed, wholly synthetic examples. No customer-derived
report, schema, output or name may be stored here. Every report's `name` starts
with `SYNTHETIC`; the pre-commit hook and CI refuse one that does not.

| Folder | Contents |
| --- | --- |
| `oracle-reports/` | Seven synthetic Oracle Reports XML files, from a simple tabular report to `phase4-complete.xml`, which combines most of the constructs the engine recognises |
| `database-schema/` | A synthetic data dictionary export and DDL script that resolve the reports' tables and columns |
| `paginated-reports/` | RDL generated from `simple-tabular.xml` and `phase4-complete.xml`; open them in Power BI Report Builder to see the conversion result |
| `powerbi-projects/` | Power BI projects generated from the same two reports; open the `.pbip` files in Power BI Desktop |

`uv run ora2pbi init --examples` copies the reports and schema into an empty
workspace so you can try every step. After changing the RDL or PBIP
generator, regenerate the examples with
`uv run python scripts/generate_example_reports.py`; a test fails until they
match.
