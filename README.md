# Oracle Reports to Power BI Migration Accelerator

A local-first toolkit, driven from GitHub Copilot, for moving Oracle Reports to
Power BI. It discovers and assesses your reports, plans the migration and
converts the planned reports into Power BI paginated reports (RDL), Power BI
projects (PBIP) for interactive reports, or both. A
deterministic engine, `ora2pbi`, does the work on your machine; the Copilot
agents run it and explain its summaries.

## Quick start

1. **Install Oracle Forms and Reports** (12c or 14.1.2; an older release you
   already have also works), if any of your reports are
   saved as `.rdf`: only Oracle's `rwconverter` can turn them into XML, and
   Oracle's licence does not allow it to be included here. Follow
   [Install Oracle Forms and Reports first](docs/rdf-extraction.md#install-oracle-forms-and-reports-first)
   and [Which Oracle Reports version](docs/rdf-extraction.md#which-oracle-reports-version).
   Skip this if every report is already exported as XML, or if the XML will be
   extracted on another machine.
2. **Set up once.** You need Git. Clone the repository; a downloaded ZIP does
   not work, because the protection for customer files needs a Git repository:

   ```sh
   git clone https://github.com/szenatti/oracle-reports-to-powerbi-accelerator.git
   cd oracle-reports-to-powerbi-accelerator
   ```

   Then run the bootstrap script. It installs
   [uv](https://docs.astral.sh/uv/) if it is missing, and uv installs Python
   3.12 for you:

   ```sh
   sh scripts/setup/bootstrap.sh                                    # macOS and Linux
   ```

   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\setup\bootstrap.ps1   # Windows
   ```

   The script creates the Python environment, installs the hook that stops
   customer files being committed, downloads Microsoft's RDL and Power BI
   project schemas for local checks, creates the workspace folders, warns if
   Oracle Forms and Reports is missing, and checks the installation.
3. **Add your files to `input/`.** See [What goes in `input/`](#what-goes-in-input):
   your Oracle Reports in `input/oracle-reports/` (required) and, if you can,
   a database export in `input/database-schema/` (recommended). To try the
   synthetic examples instead, run `uv run ora2pbi init --examples`.
4. **Start the migration.** In VS Code, open Copilot Chat, choose the
   **migration-orchestrator** agent and ask `Migrate my reports`. It checks for
   Oracle Forms and Reports, applies the [Step 0 defaults](#step-0-decisions)
   or the decisions you state, extracts XML from `.rdf` files, then discovers,
   assesses, plans and converts without stopping. Each report gets the target
   the assessment chose from its format, unless you state one.
5. **Review.** Open `output/README.md`, the migration summary: it lists every
   report by name, what needs attention, and links to the plan and each
   report's migration report.
6. **Finish each report.** Open the generated
   `output/paginated-reports/<report-name>.rdl` files in Power BI Report
   Builder and the `output/powerbi-projects/<report-name>/<report-name>.pbip`
   projects in Power BI Desktop, and follow the next steps in section 3 of
   each report's migration report. After changing a decision or adding files,
   ask `Convert the reports`, or `Regenerate all reports from scratch`.

> To see the result before you start, open the RDL and Power BI projects
> generated from the synthetic examples in
> [`examples/paginated-reports/`](examples/paginated-reports/) and
> [`examples/powerbi-projects/`](examples/powerbi-projects/).

In Copilot CLI, choose the agent with `/agent`. Every step can also be run in
the terminal; see the [user guide](docs/user-guide.md).

## What goes in `input/`

| Folder | What to add | Needed? |
| --- | --- | --- |
| `input/oracle-reports/` | Your Oracle Reports: `.rdf` files, XML exported from Oracle Reports, or both. Add attached PL/SQL libraries (`.pll`, or `.pld` text) too. `.rdf` files are converted to XML automatically when Oracle Forms and Reports is installed | **Required**: at least one report |
| `input/database-schema/` | An offline description of the database the reports query: Oracle DDL scripts (`.sql`) or data dictionary CSV exports (`all_tables.csv`, `all_tab_columns.csv` and others) made with the [export script](scripts/extraction/export-dictionary.sql) | **Recommended**, not required. See [exporting the schema](docs/database-schema-export.md) |

The engine never connects to a database, so the database export is its only
way to check that the tables, views and columns the reports query exist.
Without it, every step still runs and the generated reports and Power BI
projects are the same, but:

- table and column references cannot be checked, so a missing view, a typo or
  an object in another schema or database is found only when the report first
  runs against the database;
- the inventory has no database dependencies, and queries are recorded as
  `unavailable` instead of `resolved` or `partial`;
- `output/README.md` lists "Database catalogue is empty" under "Needs
  attention", and the assessment records `DATABASE_OBJECT_UNRESOLVED`.

Add the export later and run `Regenerate all reports from scratch` to fill
these in. Customer files stay in `input/` and `output/`, which Git ignores.

## How it works

```mermaid
flowchart LR
    R["Oracle .rdf<br/>input/oracle-reports"] --> X["Extract XML<br/>Oracle rwconverter"]
    X --> A["Oracle Reports XML<br/>input/oracle-reports"]
    S["Database export, optional<br/>input/database-schema"] --> B
    A --> B["Discover<br/>inventory and CRD"]
    B --> C["Assess<br/>score, band, target"]
    C --> D["Plan<br/>waves, risks, tests"]
    D --> F["Convert<br/>RDL or PBIP, trace, checks"]
    F --> G["Review in Report Builder<br/>or Power BI Desktop"]
```

| Step | Command | What you get |
| --- | --- | --- |
| Extract XML | `output/extraction/rwconverter` script, written by discover | XML for every `.rdf`, checked one by one; any failure is reported |
| Discover | `ora2pbi discover` | An inventory, a Common Report Definition (CRD) per report and a migration summary per report |
| Assess | `ora2pbi assess` | A complexity score, band and target recommendation per report |
| Plan | `ora2pbi plan` | Waves, dependencies, risks and test requirements |
| Convert | `ora2pbi convert` | An `.rdl` file, a Power BI project, or both, with a trace and static check results, per planned report |

After every step, `output/README.md` summarises the whole migration, with one
row per report, and links to every other document the engine has written.

The engine never runs report SQL, never connects to a database and never
sends report content anywhere. Each report's migration summary,
`output/migration-reports/migration-<report-name>.md`, gains a section at every
step.

## Step 0 decisions

The orchestrator does not stop for decisions: it uses what you state in your
request and otherwise the defaults below, records them in the local
`config/migration.yaml`, which is never committed, and tells you at the end
which values it used. From a terminal, `uv run ora2pbi configure --defaults`
applies the same defaults.

| Decision | Options | Default |
| --- | --- | --- |
| Database strategy: the database the reports will read | `oracle-retained`, `azure-sql-mi`, `azure-sql-db`, `fabric-warehouse`, `fabric-lakehouse`, `offline-assessment` | `oracle-retained`: the reports keep using the Oracle database and their SQL is kept exactly as written |
| Report target | `paginated`, `interactive`, `both`, `auto` | `auto`: chosen per report from its format by the assessment; `paginated` when inconclusive. A target you state applies to every report |
| Report language | A language tag such as `en-AU` | This computer's language, else `en-US` |
| Page size | `letter`, `a4` | The size in each report's XML, else Oracle's default, `letter` |

To change a decision, say it in your request, for example
`Migrate my reports as both paginated and interactive, in en-GB on A4 paper`.
More examples are in the [user guide](docs/user-guide.md#stating-decisions-in-your-request).

To give one report a different target, name it in your request or add it under
`targets.overrides` in `config/migration.yaml`; that wins over the target for
every report.

## Databases

This toolkit migrates reports, not databases. The reports are converted to
read the database you provide: if it is the Oracle database they use today,
the reports keep their Oracle SQL; if it is a SQL Server, Azure SQL or Fabric
database, they need T-SQL. It never moves data, converts schemas or rewrites
SQL itself.

To migrate the database from Oracle to SQL Server, use the companion
[oracle-to-tsql](https://github.com/szenatti/oracle-to-tsql) toolkit, a Copilot-powered
toolkit that evaluates, converts and validates Oracle SQL and PL/SQL as T-SQL.
Then choose the SQL Server strategy here.

| Your database | Strategy | Status |
| --- | --- | --- |
| The existing Oracle database | `oracle-retained` | Available: reports and Power BI projects read Oracle through a gateway |
| A SQL Server, Azure SQL or Fabric database migrated with oracle-to-tsql | `azure-sql-mi`, `azure-sql-db`, `fabric-warehouse` or `fabric-lakehouse` | Not available yet: generating reports from the T-SQL versions of their queries is planned; discover, assess and plan already run |
| None yet, assessment only | `offline-assessment` | Available, with the queries kept as Oracle SQL |

## What is converted

Each converted report becomes one RDL file with an embedded Oracle data source.
Queries keep their SQL, parameters become report parameters, break groups
become table groups, and simple formulas, summaries and format masks become
expressions. Report-level formulas that compute a value from parameters, such
as a default date range or a user-name lookup, are evaluated by Oracle itself
in hidden parameters, so the queries keep their SQL. Anything that cannot be
converted faithfully, such as PL/SQL triggers, lexical parameters or
master-detail links, appears as a visible
`[Manual: …]` placeholder and a finding, so nothing is lost silently. Every
component is listed in a trace file with its status: `auto`, `manual` or
`unsupported`. Details: [paginated conversion](docs/paginated-conversion.md).

Reports that target `interactive` or `both` also become a Power BI project: a
semantic model whose import tables run the original Oracle SQL, with
parameters written into it at refresh, DAX calculated columns and measures for
the formulas and summaries that convert safely, and a table-first report page
with tables, matrices, cards and slicers. Details:
[Power BI project conversion](docs/powerbi-project-conversion.md).

## Status and limits

- **Available:** discovery, assessment, planning, and conversion to
  paginated reports and Power BI projects, with static checks (L0, schema and
  L1).
- **Not available yet:** data and rendering validation, deployment, and
  reports that read a SQL Server database. Database migration itself is out
  of scope; use [oracle-to-tsql](https://github.com/szenatti/oracle-to-tsql).
- **Nothing fails silently.** Phases report `needs_attention` for reports
  that need extraction, are invalid or cannot be assessed, the extraction
  scripts check every output, and `output/README.md` lists everything that
  needs attention by report name.

## Protecting customer data

- Customer files live only in `input/` and `output/`. Git ignores both, and the
  hook blocks commits of customer files, generated reports and Power BI
  projects, unexpected kinds of file and likely secrets; CI repeats the check
  on every push and pull request. For sensitive estates, keep the workspace
  outside the clone with `ORA2PBI_WORKSPACE`.
- Agents may read and write `input/` and `output/`. What they read can be
  sent to the model service that runs them, so use one your organisation has
  approved for customer data.
- Customer files and decisions never travel with the repository; on a new
  machine, follow the [new machine checklist](docs/user-guide.md#11-setting-up-a-new-machine).
- Read [security and privacy](docs/security-and-privacy.md) before adding
  customer files.

## Project structure

```text
scripts/setup/          Bootstrap (installs uv if missing), hook installers and schema downloads
scripts/extraction/     Oracle rwconverter wrapper and the dictionary export query
input/                  Your Oracle Reports and schema exports (never committed)
output/                 Inventory, plans, RDL, Power BI projects and summaries (never committed)
examples/               Synthetic reports, schema, generated RDL and Power BI projects
config/                 *.example.yaml templates; your local copies stay uncommitted
src/ora2pbi/            The engine
.github/agents/         The migration-orchestrator agent
.github/skills/         The reference skill Copilot uses to explain the outputs
docs/                   Guides for every step
```

## Documentation

- [User guide](docs/user-guide.md): every step in detail, with terminal commands
- [Paginated conversion](docs/paginated-conversion.md)
- [Power BI project conversion](docs/powerbi-project-conversion.md)
- [Security and privacy](docs/security-and-privacy.md), including MCP servers
- [Discovery outputs](docs/discovery-outputs.md)
- [Common Report Definition](docs/common-report-definition.md)
- [Assessment methodology](docs/assessment-methodology.md)
- [Migration planning](docs/migration-planning.md)
- [Oracle Reports source extraction](docs/rdf-extraction.md), including installing Oracle Forms and Reports
- [Offline database schema export](docs/database-schema-export.md)
- [Security policy](SECURITY.md)
- [Contributing](CONTRIBUTING.md) and [code of conduct](CODE_OF_CONDUCT.md)

## Licence

This project is distributed under the MIT licence. See [LICENSE](LICENSE).
