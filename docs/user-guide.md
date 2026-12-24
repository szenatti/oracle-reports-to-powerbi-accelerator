# User guide

This guide walks through a migration from set-up to converted reports. The
[README](../README.md) has the short version. Every step can be run by the
**migration-orchestrator** agent in Copilot Chat or by the commands shown
here, in any terminal: PowerShell 5.1 or 7 on Windows, and bash or zsh on
macOS and Linux.

## 1. Prerequisites

- **Oracle Forms and Reports, first** (12c or 14.1.2, or an older release you
  already have; see
  [Which Oracle Reports version](rdf-extraction.md#which-oracle-reports-version)),
  if any of your reports are saved as
  `.rdf`, `.rex`, `.pll` or `.jsp`. Only Oracle's `rwconverter` can turn them
  into XML, and Oracle's licence does not allow it to be included here. Follow
  [Install Oracle Forms and Reports first](rdf-extraction.md#install-oracle-forms-and-reports-first).
  Skip it if every report is already exported as XML, or if the XML will be
  extracted on another machine. The orchestrator checks for it first and asks
  you to install it when it is missing.
- Git, to clone this repository. A downloaded ZIP does not work, because the
  protection for customer files needs a Git repository.
- [uv](https://docs.astral.sh/uv/getting-started/installation/). The bootstrap
  script installs it if it is missing, and uv installs Python 3.12.
- VS Code with GitHub Copilot Chat, or Copilot CLI, to use the agents.
- Power BI Report Builder, on Windows, to open and finish converted paginated
  reports, and Power BI Desktop, on Windows, to open converted Power BI
  projects (`.pbip`).

You do not need an Oracle client, a database connection, Power BI Desktop or a
Microsoft account to discover, assess, plan or convert.

## 2. Set up

Clone the repository, then run the bootstrap script once from its root. It is
safe to rerun.

```sh
git clone https://github.com/szenatti/oracle-reports-to-powerbi-accelerator.git
cd oracle-reports-to-powerbi-accelerator
```

```sh
sh scripts/setup/bootstrap.sh
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup\bootstrap.ps1
```

Use `pwsh` instead of `powershell` for PowerShell 7. The script:

1. installs `uv` with Astral's official installer if it is missing; set
   `ORA2PBI_NO_UV_INSTALL=1` to forbid that and install it yourself;
2. creates the Python 3.12 environment from the locked versions in `uv.lock`;
3. installs the pre-commit hook that blocks commits of customer files,
   generated reports and projects, unexpected kinds of file and likely
   secrets, refreshing an older version of the hook;
4. downloads Microsoft's RDL schema into the ignored `.ora2pbi/` folder, so
   conversion can check generated reports against it. This step is optional;
   if it fails, conversion reports the schema check as not run;
5. creates the `input/` and `output/` folders and the local
   `config/migration.yaml`;
6. checks for a configured Oracle Forms and Reports domain and warns if there
   is none;
7. runs `ora2pbi doctor` and `ora2pbi security verify`.

If your network blocks `files.pythonhosted.org`, set `UV_DEFAULT_INDEX` to your
organisation's package mirror and rerun the script. The project tells `uv` to
copy packages instead of hard-linking them (`link-mode = "copy"` in
`pyproject.toml`), because links fail with "incompatible hardlinks" on Windows
folders that are cloud-synced or filtered by security software. The hook installer never
replaces a pre-commit hook that it did not install. If you already have one,
add the check to it by hand: run `scripts/security/pre_commit.py` with Python
and keep the `# ora2pbi-pre-commit` line, because `security verify` looks for
both. If Git's `core.hooksPath` setting points to a folder shared by your other
repositories, the installer stops and prints the command that gives this clone
its own hooks folder; otherwise the hook would block commits everywhere.

To download the RDL schema later, run
`uv run python scripts/setup/fetch_rdl_schema.py`. On a machine without
internet access, save the
[MS-RDL schema page](https://learn.microsoft.com/en-us/openspecs/sql_server_protocols/ms-rdl/52ce3983-2bfc-4e72-9359-42aaf5fe4509)
elsewhere and pass it with `--from-file`. The schema is Microsoft's copyright:
it is used only for local checks and must not be committed or redistributed.

The Power BI project (PBIP) checks use Microsoft's published JSON schemas from
the [microsoft/json-schemas](https://github.com/microsoft/json-schemas)
repository. Bootstrap downloads them; to download them later, run
`uv run python scripts/setup/fetch_pbir_schemas.py`. They are stored under
`.ora2pbi/pbir-schemas/`, which Git ignores.

## 3. Choose a workspace

By default the workspace is the repository's own `input/` and `output/`
folders, which Git ignores. For sensitive estates, keep the workspace in a
private, access-controlled folder outside the clone:

```powershell
$env:ORA2PBI_WORKSPACE = 'D:\Private\ora2pbi-workspace'
uv run ora2pbi init
```

```sh
export ORA2PBI_WORKSPACE="$HOME/Private/ora2pbi-workspace"
uv run ora2pbi init
```

Every command also accepts `--workspace <folder>`. Git ignore rules, Copilot
instructions and hooks are guardrails, not operating-system access controls.

## 4. Add reports

**Synthetic examples.** `uv run ora2pbi init --examples` copies the seven
synthetic reports and the synthetic schema export into the workspace. It
refuses if the input folders already hold other files, so examples and
customer reports never mix; use a separate `--workspace` for them.

**Your reports.**

| Folder | What goes in it | Guide |
| --- | --- | --- |
| `input/oracle-reports/` | **Required.** Oracle Reports `.rdf` or XML files, and attached PL/SQL libraries (`.pll` or `.pld`). Discover writes a script that extracts XML from each `.rdf`; the orchestrator runs it, checks every result and copies the XML here | [Source extraction](rdf-extraction.md) |
| `input/database-schema/` | **Recommended, not required.** Data dictionary CSV files or Oracle DDL scripts, used to check the reports' tables and columns offline | [Schema export](database-schema-export.md) |

Without a database export, every step still runs and the generated reports
are the same, but the engine cannot check that the tables, views and columns
the reports query exist, so a missing view or a typo is found only when a
report first runs. "Needs attention" in `output/README.md` then lists
"Database catalogue is empty". Add the export later and regenerate to fill
the checks in.

Run `uv run ora2pbi security verify` before adding customer files.

## 5. Step 0: decisions and their defaults

The orchestrator does not stop to ask for these decisions. It takes each one
from your request when you state it, and otherwise applies its default. At the
end of the run it tells you which values it used and how to change them.

| Decision | Default when you do not state it | How to set it |
| --- | --- | --- |
| Database strategy: the database the reports will read | `oracle-retained`: the reports keep using the Oracle database they already query, and their SQL is kept exactly as written | `--database-strategy` |
| Report target | Chosen per report by the assessment from the report's format (print layout, charts, summaries, name); `paginated` when the assessment is inconclusive | `--target` for every report, or `auto` to let the assessment choose; `targets.overrides` per report |
| Report language | This computer's language, for example `en-AU`; `en-US` if it cannot be read. Oracle Reports XML stores no language | `--language` |
| Page size | The size each report's XML sets; Oracle's default, `letter` (8.5 by 11 inches), when it sets none | `--page-size` (`letter` or `a4`) |
| Layout profile | `faithful`: the Oracle paper layout | `conversion.profiles` per report |

The decisions are kept in the local `config/migration.yaml`, which is never
committed. From a terminal:

```sh
uv run ora2pbi configure                     # show the current decisions
uv run ora2pbi configure --defaults          # fill every empty decision with its default
uv run ora2pbi configure --target both --language en-GB --page-size a4
```

`--defaults` changes only decisions that are still empty and reports what it
set in `defaults_applied`; options you pass always win. Every migration step
refuses to run until the database strategy and a report target are set.

### Stating decisions in your request

Ask the **migration-orchestrator** agent in your own words; anything you
state replaces the default. For example:

| You ask | What happens |
| --- | --- |
| `Migrate my reports` | Every default: extracts XML from `.rdf` files, then discovers, assesses, plans and converts |
| `Migrate my reports as both paginated and interactive` | Target `both` for every report: each gets an RDL file and a Power BI project |
| `Migrate my reports as paginated reports only` | Target `paginated` for every report, whatever the assessment recommends |
| `Let the assessment choose each report's target` | Target `auto`: back to the default |
| `Migrate my reports in en-GB on A4 paper` | Language `en-GB`; page size `a4` for reports that set none |
| `Migrate my reports, keeping the database on Oracle, in en-AU, as both` | Several decisions at once |
| `Our database is now Azure SQL Managed Instance` | Strategy `azure-sql-mi`; discover, assess and plan run, and conversion reports that SQL Server reports are not available yet |
| `Migrate my Oracle database to SQL Server` | Not done here: the orchestrator points you to [oracle-to-tsql](https://github.com/szenatti/oracle-to-tsql) |
| `Convert SALES_SUMMARY as interactive only` | A `targets.overrides` entry for that report, then assess, plan and convert again |
| `Use the data-extract profile for SALES_EXTRACT_CSV and ORDERS_CSV` | `conversion.profiles` entries for those reports, then convert again |
| `Regenerate all reports from scratch` | Deletes the generated reports and projects and runs every step again with the recorded decisions |

The reports whose name or layout suggests a CSV extract are listed at the end
of the run, so you can ask for the `data-extract` profile after checking a CSV
that Oracle produced.

- **Database strategy.** The database the converted reports will read. This
  toolkit migrates reports, not databases, and never converts SQL itself.
  `oracle-retained` keeps the reports on the Oracle database they use today,
  with their SQL kept exactly as written. Choose `azure-sql-mi`,
  `azure-sql-db`, `fabric-warehouse` or `fabric-lakehouse` when the database
  has been, or will be, migrated with the companion
  [oracle-to-tsql](https://github.com/szenatti/oracle-to-tsql) toolkit; discover, assess and plan run for these, but generating
  reports that read SQL Server is not available yet. `offline-assessment`
  assesses and converts without a decision about the database. To migrate the
  database itself, use oracle-to-tsql.
- **Report target.** `paginated`, `interactive` or `both`, applied to every
  report, or `auto`, where the assessment chooses for each report and uses
  `targets.default` (`paginated`) when its rules are inconclusive. To decide
  for one report, add an entry under `targets.overrides`, for example
  `{report_id: RPT-0002, target: paginated, reason: "Printed monthly"}`; it
  wins over the target for every report.
  `interactive` produces a Power BI project (PBIP) and `both` produces a
  paginated report and a project; see
  [Power BI project conversion](powerbi-project-conversion.md).
- **Report language and page size (optional).**
  `uv run ora2pbi configure --language en-AU --page-size letter` sets the
  language for number, currency and date formats (`en-US` when not set) and
  the page size for reports whose source sets none (`letter`, Oracle's own
  default, or `a4`).
- **Data-extract profile (per report).** Reports that Oracle runs as CSV or
  delimited-data extracts can be converted as data exports by adding them
  under `conversion.profiles`; see
  [Paginated conversion](paginated-conversion.md#data-extract-profile).

Optional local overrides go in ignored copies of the examples:
`config/discovery.yaml` for include, exclude and flag decisions, each with a
reason, and `config/assessment.yaml` for different rubric weights or band
thresholds. Agent output can include customer object names and paths; see
[Security and privacy](security-and-privacy.md#agent-output). Never put
passwords, tokens or connection strings in configuration, environment files
or command arguments.

## 6. Discover, assess and plan

Ask the orchestrator `Migrate my reports`, or run:

```sh
uv run ora2pbi discover
uv run ora2pbi assess
uv run ora2pbi plan
```

- **Discover** scans the workspace without running any SQL. It writes the
  inventory to `output/inventory/`, a Common Report Definition for each XML
  report to `output/ir/`, and a migration summary per report to
  `output/migration-reports/`. Use `--reports RPT-0001` for one report and
  `--changed` to process only changed sources. See
  [discovery outputs](discovery-outputs.md).
- **Assess** scores each report, assigns a complexity band and recommends a
  target. The weights are initial and need calibrating on a pilot; the score
  is not an effort estimate. See [assessment methodology](assessment-methodology.md).
- **Plan** groups the reports into waves and lists dependencies, risks,
  business questions and test requirements. See
  [migration planning](migration-planning.md).

A step reports `needs_attention` instead of `ready` when reports still need
XML extraction, have XML that could not be read or analysed, or could not be
assessed. One such report never stops the others. A `stale` count from
discover only means those sources changed and were re-read in the same run;
run assess and plan after it.

Each of these commands, and `convert`, rewrites `output/README.md`: the
migration summary. It shows the decisions, including the report language and
page size, the progress of every step and one row per report, by name, and
links to the inventory, assessment, plan, register and each report's
migration report and paginated report. Start there; do not edit it, because the next run replaces it.

Add `--format agent` to any command to get the JSON summary that
agents use.

## 7. Review the plan

Review `output/migration-plan/plan.md` and the summaries in
`output/migration-reports/`, or ask the orchestrator to summarise them. There
is no approval step. If a covered source file changes, the plan is no longer
current; rerun the earlier steps. `uv run ora2pbi status` shows whether the
plan is current.

## 8. Convert

Ask the orchestrator `Convert the reports`, or run:

```sh
uv run ora2pbi convert
```

Add `--reports RPT-0001` to convert some of the planned reports. Each planned
report gets the outputs of its target: `paginated`, `interactive` or `both`.

| File | Contents |
| --- | --- |
| `output/paginated-reports/<report-name>.rdl` | The Power BI paginated report, named after its Oracle source file |
| `output/paginated-reports/<report-name>.trace.json` | Every source component, its status and where it went in the RDL |
| `output/powerbi-projects/<report-name>/<report-name>.pbip` | The Power BI project: a semantic model and a table-first report |
| `output/powerbi-projects/<report-name>.trace.json` | Every source component, its status and where it went in the project |
| `output/migration-reports/migration-<report-name>.md` | Section 3: summary, findings, static checks, component mapping and next steps for each target |

It also updates the migration register in `output/migration-reports/`.
Reports that are excluded by the plan or could not be assessed are skipped
with a reason. The exit code is 0 when every report converts, 1 when a report
fails, 2 when a decision or prerequisite needs attention, and 3 when there is
no current plan.

To regenerate every report from scratch, for example after updating the
toolkit, delete the generated files in `output/paginated-reports/` (`*.rdl`,
`*.proposed.rdl`, `*.trace.json` and `.generation-manifest.json`) and in
`output/powerbi-projects/` (every project folder, `*.trace.json` and
`.generation-manifest.json`), keeping `.gitkeep`, and run discover, assess,
plan and convert again. A `stale` count from discover means
those sources changed and were re-read; run assess and plan after it, and check
"Needs attention" in `output/README.md`. Deleting the files discards any edits you made to them.

Converting again is safe. If you edited a generated `.rdl` file, conversion
keeps your file and writes `<report-name>.proposed.rdl` beside it; if you
edited a project, it writes `<report-name>.proposed/`. Rerun with
`--accept-overwrite` only to discard your edits. See
[paginated conversion](paginated-conversion.md) and
[Power BI project conversion](powerbi-project-conversion.md) for what is
converted and how the checks work.

## 9. Finish each report

1. Open the `.rdl` file in Power BI Report Builder.
2. In the `OracleSource` data source, replace `SET_ORACLE_NET_SERVICE_NAME`
   with your Oracle net service name and test the connection.
3. Work through the action items in section 3 of the report's summary and
   replace every `[Manual: …]` placeholder. Hidden parameters such as
   `CF_PERIOD_START` hold formulas that Oracle evaluates; leave them as they are.
   For `FORMULA_CALLS_DATABASE_FUNCTION`, make sure the report's database
   account can execute the function.
4. Run the report against a test database and compare it with the Oracle
   output.
5. Publish it to a Power BI workspace and bind the data source to an
   on-premises data gateway that has a 64-bit Oracle client.

For a Power BI project:

1. Open the `.pbip` file in Power BI Desktop.
2. In **Transform data > Edit parameters**, set `OracleServer` to your Oracle
   net service name and the report parameters to the values to load, then
   refresh.
3. Work through the interactive findings in section 3 of the report's summary;
   recreate any formula or summary that was not converted as a measure.
4. Compare the tables and totals with the Oracle report for the same
   parameters.
5. Publish it, bind the semantic model to an on-premises data gateway with a
   64-bit Oracle client, and schedule its refresh.

Validation of data and rendering and deployment are not available yet. Static
checks are not validation.

## 10. Check status

```sh
uv run ora2pbi status
uv run ora2pbi doctor
uv run ora2pbi security verify
```

`status` summarises the work items and whether the plan is current, with every
report's name. `doctor` checks Python, the configuration, the workspace and
whether the RDL schema is available, and its `warnings` flag a workspace path
that `rwconverter` cannot read (`WORKSPACE_PATH_UNSUPPORTED_BY_RWCONVERTER`),
a workspace inside OneDrive (`WORKSPACE_IN_SYNCED_FOLDER`), and a workspace
inside another Git repository that does not ignore it
(`WORKSPACE_IN_UNPROTECTED_GIT_REPOSITORY`).

## 11. Setting up a new machine

Customer files and decisions never travel with the repository. Git ignores
`input/`, `output/` and the local `config/*.yaml` files, and the hook and CI
guard block them, so a fresh clone holds only the toolkit.

1. **Oracle Forms and Reports.** If any reports are `.rdf`, install and
   configure Oracle Forms and Reports (12c or later), or set
   `ORA2PBI_RWCONVERTER` to an older release's converter, first and check it with
   `scripts\extraction\new-rwconverter-wrapper.ps1 -Check`; see
   [Install Oracle Forms and Reports first](rdf-extraction.md#install-oracle-forms-and-reports-first).
   Otherwise extract the XML on a machine that has Oracle.
2. **Prerequisites.** Install Git. Run the bootstrap script (section 2): it
   installs `uv` with Astral's official installer when it is missing (set
   `ORA2PBI_NO_UV_INSTALL=1` to forbid that), Python 3.12 and the packages.
   Open a new terminal afterwards so that `uv` is on your `PATH`. Behind a
   proxy or package mirror, set `UV_DEFAULT_INDEX` first.
3. **Execution policy.** The scripts run with `-ExecutionPolicy Bypass`. If
   your organisation enforces a policy such as `AllSigned`, ask for the
   scripts to be approved or signed.
4. **Workspace.** Keep customer files in an access-controlled local folder,
   ideally outside the clone and outside OneDrive or other synced folders, and
   select it with `ORA2PBI_WORKSPACE`. The path must not contain `(`, `)` or
   `,`, which `rwconverter` cannot read. `ora2pbi doctor` warns about these.
5. **Customer files.** Copy the Oracle sources (`.rdf`, `.xml`, `.pll`, `.pld`)
   and the database catalogue export into `input/` through an approved secure
   channel, never through Git. Previous `output/` results are not needed; the
   steps regenerate them.
6. **Decisions.** Nothing to copy: the orchestrator applies the defaults in
   section 5, or the decisions you state in your request. Recreate any
   `targets.overrides`, `conversion.profiles`, `config/discovery.yaml` and
   `config/assessment.yaml` changes, by stating them in your request or
   copying the files through an approved secure channel.
7. **Oracle converter.** On Windows, create the batch-mode converter with
   `scripts\extraction\new-rwconverter-wrapper.ps1`; it holds machine-specific
   paths, so create it on each machine. See [RDF extraction](rdf-extraction.md).
8. **VS Code.** Open the folder, then reload the window
   (**Developer: Reload Window**) so that Copilot uses the current agent,
   instructions and skill. Choose the **migration-orchestrator** agent.
9. **Check.** Run `uv run ora2pbi doctor` and `uv run ora2pbi security verify`,
   then ask the orchestrator to migrate the reports. After each step, read
   "Needs attention" in `output/README.md`.

## For contributors

Read [CONTRIBUTING.md](../CONTRIBUTING.md) first: it explains how to report
problems and propose changes without sharing customer data. Run the quality
checks before committing:

```sh
uv run ruff check .
uv run mypy src
uv run pytest
```

After changing the Pydantic models or the RDL generator, regenerate the
checked-in schemas and example reports:

```sh
uv run python scripts/generate_schemas.py
uv run python scripts/generate_example_reports.py
```

The examples and tests use synthetic data only. CI runs on one
`ubuntu-latest` runner. Windows and macOS are supported environments, but CI
does not run on them.
