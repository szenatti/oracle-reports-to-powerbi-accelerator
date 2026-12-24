# Offline Oracle schema export

The export is recommended but not required. Without it, every step still runs
and the generated reports are the same, but discovery cannot check that the
tables, views and columns the reports query exist, and `output/README.md`
lists "Database catalogue is empty" under "Needs attention".

Discovery uses local schema metadata only. It never connects to Oracle or runs SQL
found in reports. The catalogue accepts Oracle DDL scripts and CSV exports
named `all_tables.csv`, `all_views.csv`, `all_tab_columns.csv`,
`all_constraints.csv`, `all_cons_columns.csv`, `all_synonyms.csv`,
`all_dependencies.csv` and `all_source.csv`. Each CSV must contain the columns
listed below; column order and case do not matter.

| Export | Required columns |
|---|---|
| `ALL_TABLES` | `OWNER,TABLE_NAME` |
| `ALL_VIEWS` | `OWNER,VIEW_NAME` |
| `ALL_TAB_COLUMNS` | `OWNER,TABLE_NAME,COLUMN_NAME,DATA_TYPE,NULLABLE,DATA_LENGTH,DATA_PRECISION,DATA_SCALE,COLUMN_ID` |
| `ALL_CONSTRAINTS` | `OWNER,CONSTRAINT_NAME,CONSTRAINT_TYPE,TABLE_NAME,R_CONSTRAINT_NAME` |
| `ALL_CONS_COLUMNS` | `OWNER,CONSTRAINT_NAME,TABLE_NAME,COLUMN_NAME,POSITION` |
| `ALL_SYNONYMS` | `OWNER,SYNONYM_NAME,TABLE_OWNER,TABLE_NAME,DB_LINK` |
| `ALL_DEPENDENCIES` | `OWNER,NAME,TYPE,REFERENCED_OWNER,REFERENCED_NAME,REFERENCED_TYPE` |
| `ALL_SOURCE` | `OWNER,NAME,TYPE,LINE,TEXT` |

`ALL_*` views describe objects accessible to the connected database user.
The supplied read-only script selects only the columns required by this
catalogue and spools CSV files to the current directory. `ALL_SOURCE.TEXT`
contains stored source code; treat these exports as confidential customer
metadata and logic.

## Run the DBA export script

Create a private working directory such as `output/extraction/schema/`, change
to it, and start SQL*Plus 12.2+ or SQLcl without credentials on the process
command line. Connect interactively using the organisation's approved
authentication method, then run `scripts/extraction/export-dictionary.sql`.
The SQL file executes only `SELECT` statements against the listed `ALL_*`
dictionary views. SQLcl compatibility has not been independently tested.

**PowerShell 5.1 or 7**

```powershell
New-Item -ItemType Directory -Force .\output\extraction\schema | Out-Null
Set-Location .\output\extraction\schema
sqlplus /nolog
```

At the SQL*Plus prompt:

```sql
CONNECT user@service
@..\..\..\scripts\extraction\export-dictionary.sql
EXIT
```

**Bash or Zsh**

```sh
mkdir -p output/extraction/schema
cd output/extraction/schema
sqlplus /nolog
```

At the SQL*Plus prompt:

```sql
CONNECT user@service
@../../../scripts/extraction/export-dictionary.sql
EXIT
```

SQL*Plus prompts for the password; never include it in a command, script, log
or source file. For SQLcl, start `sql /nolog` instead and run the same script
with the same relative path.

After reviewing the CSVs, copy them into `input/database-schema/` and run
discovery again. Do not place customer exports in `examples/` or `tests/`.
Missing CSV views are allowed but reduce catalogue coverage; reports with
unresolved or ambiguous table references receive findings.

The script does not query DBA views, request `SELECT ANY DICTIONARY`, change
database state or fetch report data. Follow the least-privilege process and
confirm each export's scope with the customer's DBA.

## DDL input

Place customer-provided `.sql` DDL under `input/database-schema/`. SQLGlot's
Oracle dialect parses local `CREATE TABLE`, `CREATE VIEW`, `CREATE SYNONYM` and
package specifications where supported. Parsing is static: no DDL is executed.
Exported DDL often joins statements without a separator, for example
`NOPARALLELCOMMENT ON COLUMN ...` or `ENABLECREATE UNIQUE INDEX ...`, and
carries storage clauses. When the file does not parse as a whole, or parses
but loses tables, each `CREATE TABLE`, `CREATE VIEW` and `CREATE SYNONYM` is
read on its own, together with primary and unique keys from `ALTER TABLE`.
Statements inside comments and string literals, such as a commented-out
`CREATE TABLE` or a `COMMENT ON` text that quotes one, are ignored;
objects that parse are kept even when other statements fail. The
`DDL_READ_BY_STATEMENT` finding gives the counts, and `DDL_PARSE_UNCERTAIN`
reports table definitions that could not be read. A view that a report uses
but the DDL does not define stays a `MISSING_CATALOGUE_OBJECT` finding; ask
the DBA for its definition.
Unsupported or malformed statements are reported as uncertain rather than
silently treated as successfully catalogued.

## Sources

- [ALL_TABLES](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/ALL_TABLES.html)
- [ALL_VIEWS](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/ALL_VIEWS.html)
- [ALL_TAB_COLUMNS](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/ALL_TAB_COLUMNS.html)
- [ALL_CONSTRAINTS](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/ALL_CONSTRAINTS.html)
- [ALL_CONS_COLUMNS](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/ALL_CONS_COLUMNS.html)
- [ALL_SYNONYMS](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/ALL_SYNONYMS.html)
- [ALL_DEPENDENCIES](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/ALL_DEPENDENCIES.html)
- [ALL_SOURCE](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/ALL_SOURCE.html)
- [SQLGlot Oracle dialect](https://github.com/tobymao/sqlglot/blob/main/sqlglot/dialects/oracle.py)
