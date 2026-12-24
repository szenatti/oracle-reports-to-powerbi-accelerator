# Oracle Reports source extraction

## Scope and prerequisites

Discovery does not parse the proprietary RDF binary format and never runs Oracle
software. `ora2pbi discover` identifies `.rdf`, `.rex`, `.pll` and `.jsp` files
and generates scripts, run by you or by the orchestrator, at `output/extraction/rwconverter.sh` and
`output/extraction/rwconverter.ps1`. The scripts contain explicit file paths,
`BATCH=YES`, `OVERWRITE=NO` and no credentials. They do not use source
wildcards.

The scripts use the `rwconverter` command-line keywords that Oracle has
documented since Reports 9i; see
[Which Oracle Reports version](#which-oracle-reports-version). The source-type (`STYPE`) values and the
file-based `SOURCE` rules below are documented in the 12.2.1 command-line
reference. Use an Oracle Reports installation entitled for the customer's
environment, on an operating system certified for that installation. Verify
the exact installed release and platform before running the scripts. Older
6i/9i reports may require opening and resaving in a supported Builder release;
no claim is made that every legacy report extracts without repair.

The Oracle Reports Tools component must be configured on the host that runs
the scripts. In a 12c domain, the scripts are commonly installed under
`${DOMAIN_HOME}/reports/bin`; Oracle documents `rwconverter.sh` for Unix and
`rwconverter.bat` for Windows. Add that directory to `PATH`, or set
`ORA2PBI_RWCONVERTER` to the converter executable's full path. The generated
scripts also look for `rwconverter` after the platform-specific executable.

Oracle software, the converter and Oracle's XML DTD are not bundled or
redistributed. The customer is responsible for licensing, deployment
entitlement, access approvals and compliance with Oracle terms.

## Which Oracle Reports version

You do not need the release your reports were written in. Any Oracle Reports
release your organisation is licensed for, and that can open the reports, can
extract them: a newer converter reads older `.rdf` files in memory and writes
XML, without changing the sources.

| Release | Status for extraction |
| --- | --- |
| 12c (12.2.1.x) | Tested on the pilot. On Windows, `new-rwconverter-wrapper.ps1` finds the configured domain |
| 14.1.2 | Still includes Oracle Reports, which Oracle has deprecated. It uses the same domain layout and `rwconverter` keywords, so the wrapper is expected to work; not yet tested |
| 11g, 10g and 9i | `rwconverter` with `DTYPE=XMLFILE` is documented since 9i. These releases have no 12c-style domain, so set `ORA2PBI_RWCONVERTER` to their converter, for example `%ORACLE_HOME%\bin\rwconverter.exe`, in a shell where the release's Oracle environment is set. Not yet tested |
| 6i | Not verified. Open and save the reports in a later Reports Builder first, or export them as XML from 6i if your installation supports it |

The XML format is stable: the pilot's 12c exports declare
`DTDVersion="9.0.2.0.10"`, so XML from other releases is expected to parse.
Any element the engine does not recognise is flagged as
`UNMODELLED_XML_NOT_CONVERTED`, never dropped. Reports already exported as
XML by any release need no Oracle installation at all. Whatever the release,
a converter that returns before it finishes, such as a `.bat` file that uses
`start`, is refused by the extraction script, because its exit code would
always report success.

Oracle Reports is deprecated: Oracle plans only critical fixes for it
([14.1.2 release notes](https://docs.oracle.com/en/middleware/developer-tools/forms/14.1.2/releasenotes-fnr/deprecated-and-desupported-features.html)).
Extraction is a one-time step, so this does not affect the migration.

## Install Oracle Forms and Reports first

Install Oracle Forms and Reports before migrating any report saved as `.rdf`,
`.rex`, `.pll` or `.jsp`; it is the first step of the migration. Reports that
are already exported as Oracle Reports XML do not need it. The orchestrator
checks for it before anything else and asks you to install it when it is
missing.

1. **Get the software** through your organisation's Oracle licence, normally
   from the Oracle Software Delivery Cloud. Choose the release your
   organisation uses, 12c or 14.1.2, on a certified Windows or Linux version.
   If you already have an older release installed, you can use it instead;
   see [Which Oracle Reports version](#which-oracle-reports-version).
2. **Install it** by following Oracle's *Installing and Configuring Oracle
   Forms and Reports* guide for that release: a certified JDK, the Oracle
   Fusion Middleware Infrastructure, then Oracle Forms and Reports. The exact
   prerequisites depend on the release; follow Oracle's guide rather than this
   summary.
3. **Configure a domain** with the Configuration Wizard that includes the
   Reports Tools component. `rwconverter` comes from that component; its
   configured scripts are under
   `<domain home>/reports/bin`, for example
   `C:\Oracle\Middleware\user_projects\domains\<domain>\reports\bin`.
4. **Check it.** On Windows run
   `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\extraction\new-rwconverter-wrapper.ps1 -Check`;
   it exits with code 0 when it finds a configured domain, or when
   `ORA2PBI_RWCONVERTER` names an existing converter. On macOS and Linux,
   add `<domain home>/reports/bin` to `PATH` or set `ORA2PBI_RWCONVERTER`. The
   bootstrap scripts run the same check and warn when nothing is found.

On the pilot machine, `rwconverter` converted RDF to XML in batch mode without
a database login and without a running WebLogic server. Oracle's documentation
does not state this, so it is unverified for other releases.

If you cannot install Oracle on the machine that runs the migration, extract
the XML on a machine that has it, as described below.

## Review and run the generated scripts

First run `ora2pbi security verify` and `ora2pbi configure --defaults`, then
run `ora2pbi discover`. Review the generated explicit
file list locally before running it. The engine does not read the generated
scripts through its agent output.

**Windows PowerShell 5.1**

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\output\extraction\rwconverter.ps1
```

**PowerShell 7**

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File .\output\extraction\rwconverter.ps1
```

**Bash or Zsh**

```sh
bash output/extraction/rwconverter.sh
```

The scripts resolve paths relative to their own location and write extracted
XML or PLD files under `output/extraction/converted/`. Attached `.pll`
libraries are listed before reports, as Oracle's conversion guidance requires.
The PowerShell script is UTF-8 with a BOM so Windows PowerShell 5.1 preserves
non-ASCII source paths.
Check the converter's output and logs. Copy the XML and PLD extracts into the
matching `input/` subfolders before running discovery again; the engine
itself never writes to `input/`.

If Oracle Reports is installed on a separate host, copy the required `input/`
sources and `output/extraction/` scripts there with the same relative
directory layout. Run the appropriate script on that host, then bring back
only the converted XML and PLD files into the matching workspace folders.
Do not copy customer source content into tickets, chat, logs or other
unapproved locations.

### Choosing the converter on Windows

Use the configured Reports domain's converter, not the
`bin\rwconverter.bat` in the Oracle home, which is an unconfigured template
that still contains `$$domain_home$$`. The domain's
`user_projects\domains\<domain>\reports\bin\rwconverter.bat` starts the
converter with `start`, which returns at once and always reports success;
Oracle's own comment in the file says not to use `start` in batch mode. Create
a batch-mode wrapper with:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\extraction\new-rwconverter-wrapper.ps1
$env:ORA2PBI_RWCONVERTER = "$env:LOCALAPPDATA\ora2pbi\rwconverter-batch.bat"
```

The script finds the configured domain under the usual Oracle folders, reads
its `DOMAIN_HOME` and `COMPONENT_NAME`, and writes a wrapper outside the
workspace that sets up the same environment and runs `rwconverter.exe`
directly. Pass `-DomainHome <folder>` when it finds more than one domain, and
`-Destination <file>` to write the wrapper elsewhere. It never changes Oracle's
files, and it stops with a message when it finds no configured domain. The
wrapper holds machine-specific paths, so create it on each machine rather than
copying it.

### What the scripts check

The generated scripts never report success without a result. For each source
they:

- skip it, with a `SKIPPED` line, when a valid output already exists; delete the
  output to extract it again;
- run the converter and record `FAILED` when it exits non-zero, writes no
  file, writes an empty file, or writes XML that is malformed or has no
  `<report>` root;
- print `OK` otherwise.

They write only under `output/extraction/converted/` and refuse any other
destination. They end with an `Extraction summary` line and exit with code 1 if any source
failed. The PowerShell script also refuses, before converting anything, a
converter that is Oracle's unconfigured template or that uses `start`, and the
Bash script refuses an unconfigured template.

### Why Oracle is not included

Oracle Forms and Reports is licensed Oracle software. Its licence does not
allow it to be redistributed, it needs a configured WebLogic domain, and it is
several gigabytes, so this repository cannot package it. When the machine that
runs the migration has no Oracle installation, run the extraction on a machine
that has one, as described above: copy the `.rdf` sources and
`output/extraction/` there with the same folder layout, run the script, and
bring back only the converted XML and PLD files through an approved secure
channel.

### Letting the agent run the script

The `migration-orchestrator` agent can run the generated script for you on the
machine where Oracle Reports is installed. It runs `ora2pbi security verify`
first, sets `ORA2PBI_RWCONVERTER` only to a converter path you have confirmed,
creating the batch-mode wrapper above with
`scripts\extraction\new-rwconverter-wrapper.ps1` on Windows,
sends the console output to `output/extraction/rwconverter.log`, and then
reads the log, checks the converted files and copies them into the matching
`input/` folders. Review the generated file list before asking the agent to
run the script.

## Supported source and destination pairs

The generated command uses one explicit source per invocation:

| Source | `STYPE` | `DTYPE` | Result |
|---|---|---|---|
| `.rdf` | `RDFFILE` | `XMLFILE` | Oracle Reports XML |
| `.rex` | `REXFILE` | `XMLFILE` | Oracle Reports XML |
| `.jsp` | `JSPFILE` | `XMLFILE` | Paper-layout XML; web-layout coverage is not promised |
| `.pll` | `PLLFILE` | `PLDFILE` | ASCII PL/SQL library source |
| `.rep` | — | — | Inventory-only; request the original `.rdf` or `.xml` |

Oracle documents `STYPE` values as `PLDFILE|PLLFILE|RDFFILE|REXFILE|XMLFILE|JSPFILE`.
For file-based sources, wildcards are invalid. `SOURCE` lists use parentheses
and comma separators; this generator emits one file per invocation and skips
paths containing `(`, `)` or `,`, recording a finding instead. The engine
never invokes `rwconverter`. Oracle's documentation does not establish that
every conversion works without a database login. If the customer's
installation asks for credentials or reports a login requirement, stop and
follow the organisation's approved credential process; do not add a password
to a script or command line.

Attached libraries, images and other referenced files may remain external to
the XML export. Discovery records missing dependencies for manual follow-up.

## Sources

- [Oracle Reports 12c BATCH keyword](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_cla005.htm)
- [Oracle Reports 12c DTYPE keyword](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_cla006.htm)
- [Oracle Reports 12c OVERWRITE keyword](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_cla007.htm)
- [Oracle Reports 12c SOURCE and STYPE keywords (A.8.13 and A.8.19)](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_cla008.htm)
- [Oracle Reports 12c Reports shell scripts and batch files](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_adminem001.htm)
- [Oracle Reports 12c converting attached PL/SQL libraries](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_cla002.htm)
- [Oracle Reports XML guide](https://docs.oracle.com/middleware/12213/formsandreports/use-reports/pbr_xml.htm)
