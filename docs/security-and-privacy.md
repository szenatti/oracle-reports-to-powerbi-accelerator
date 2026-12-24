# Security and privacy

## Scope and assurance

The engine discovers, assesses, plans and converts reports locally. It reads
untrusted report files only for deterministic scanning, XML census and
conversion of the resulting definitions; it does not execute report SQL or make
network calls. Report text is escaped for each language it is written into:
Visual Basic, DAX, Power Query, TMDL, and the Bash and PowerShell extraction
scripts. The only downloads are the optional RDL schema from Microsoft
Learn and Power BI project JSON schemas from Microsoft's `json-schemas`
repository, which the setup scripts fetch; neither sends customer data. The pre-commit
hook, `.gitignore` and CI guard are complementary controls, not a confidentiality
boundary or a substitute for endpoint security, private storage, code review or
organisational approval. Git ignore can be bypassed with force-add; CI detects
tracked customer files only after a push.

## Data classes

| Class | Examples | Handling |
|---|---|---|
| C0 — Public or synthetic | Toolkit code, synthetic examples and tests | May be committed after review |
| C1 — Customer metadata | Report, table and column names; counts; complexity | Keep local; agent output can include them, for example in CRD trace IDs and workspace paths |
| C2 — Customer logic | SQL, PL/SQL, report layout, generated RDL, PBIP and TMDL | Keep local; agents may read it in `input/` and `output/` |
| C3 — Customer data | Query results, sample output and reconciliation values | Never send to agents; the engine does not query databases or process result sets |
| C4 — Secrets | Passwords, tokens, wallets and connection strings | Never commit; use an approved secret manager or operating-system keychain |

Generated artifacts, logs, errors and metadata may also be confidential.
Treat files in both `input/` and `output/` as customer-derived.

Agents may read, create, edit, move and delete files in `input/` and
`output/`, including running the generated RDF extraction
script; see [Oracle Reports source extraction](rdf-extraction.md).

## Agent output

There is no AI access setting. `--format agent` returns the engine's summaries
as unfiltered JSON: report IDs, scores, counts, codes and statuses, plus C1
metadata such as CRD trace IDs, which embed customer object names, and the
workspace path. The summaries contain no SQL, PL/SQL or query results, but
agents can also read report files and generated reports directly (C2).
Everything an agent sees can be sent to the model service that runs it, so
confirm that your organisation has approved that service for C1 metadata and
C2 logic before using an agent with customer files. `ai.access` and `ai.approval`
settings left in an older `config/migration.yaml` are ignored.

Agent instructions are guidance, not access control. Do not rely on a prompt,
skill, ignore rule or content exclusion as the only protection.

## Data boundary

The preferred customer setup is an access-controlled workspace outside the
repository, selected with `ORA2PBI_WORKSPACE`. The in-repository `input/` and
`output/` folders remain empty placeholders by default. Local execution does
not imply local model processing: prompts, snippets and tool results may be
sent to Copilot or a remote MCP service when those services are used.

Do not send customer names, SQL, report content, sample outputs, query results,
credentials or connection strings to documentation search, unapproved MCP
servers, or any AI service that your organisation has not approved for them.
The model service behind the agents is one such service: agents read report
files, so approve it for C1 and C2 content first, or run the engine from a
terminal without an agent.

## MCP servers

The repository's [`.mcp.json`](../.mcp.json) configures only the Microsoft
Learn server, for public documentation queries. No step needs an MCP server:
the engine and the agents work locally.

If your organisation approves another server, add it to your own Copilot user
configuration, for example `~/.copilot/mcp-config.json`, not to the
repository's `.mcp.json`. Merge the entry rather than replacing the file; the
location can depend on `COPILOT_HOME` and on where the harness runs. Keep tool
approvals manual. Database tools would need an approved metadata-only account
and approval for each call. Never store tokens, passwords or populated
authentication headers in a shared file; `ora2pbi security verify` checks
`.mcp.json`, the ignored `.mcp.local.json`, `.vscode/mcp.json` and
`.github/mcp.json` for literal secrets.

MCP tool inputs and results may enter model context or reach the connected
service. For the configuration format, environment references and
authentication limits, see the
[VS Code MCP configuration reference](https://code.visualstudio.com/docs/agents/reference/mcp-configuration).

## Repository controls

- `.gitignore` excludes customer input/output, local `.env` files, local YAML
  decisions, common Oracle wallet/database files, PBIX files and the `.ora2pbi/`
  tool cache while retaining empty `.gitkeep` placeholders.
  The cache holds Microsoft's RDL schema and Power BI project schemas, which
  are downloaded for local checks only and must not be committed or
  redistributed.
- The local pre-commit hook blocks staged customer workspace content, any kind
  of file that a folder is not expected to hold (such as SQL and JSON exports,
  screenshots, archives, generated `.rdl` files and Power BI projects, which
  embed customer SQL and names), example reports that are not named
  `SYNTHETIC…`, files over 10 MiB and likely secrets: private keys, passwords
  in assignments, connection strings and Oracle DDL, and common access tokens.
  The rules are in [`protection.py`](../src/ora2pbi/protection.py). The hook can
  be bypassed, and pattern checks can produce false positives or negatives.
- `customer-data-guard.yml` applies the same rules to every tracked file on
  each push and pull request, because contributors may not have the hook. It is
  detective, not preventive.
- `ora2pbi security verify` checks that the hook is installed, executable and
  runs the check; canary ignore behaviour; tracked customer paths, customer-type
  files and local configuration; and literal secrets in MCP JSON, including
  authorisation headers.
- GitHub secret scanning and push protection should be enabled where available.
  These features detect supported secret patterns, not arbitrary customer data.

The hook installers do not modify Git configuration and refuse to overwrite a
pre-existing hook that they did not install; they refresh an older ora2pbi
hook. They also refuse a hooks folder outside this repository, which
`core.hooksPath` can set, because the hook would then run in, and block, every
other repository that uses it. `security verify` accepts only a hook that
contains the `# ora2pbi-pre-commit` line and runs
`scripts/security/pre_commit.py`, so a hook merged by hand must keep both. Test
installers and hook behaviour only in temporary Git repositories, not in this
shared worktree.

## Customer responsibilities before adding data

1. Confirm that your clone of this toolkit and the selected local workspace
   are access-controlled and approved for the data classification.
2. Run `ora2pbi security verify`; do not proceed if any check fails.
3. Keep credentials out of report exports, YAML files, MCP files, command
   arguments, source control and logs.
4. Confirm that the model service your agents use is approved for C1 customer
   metadata and C2 customer logic, which agents can read.
5. Configure Copilot content exclusion if available, understanding its
   documented limitations; prefer a separate VM or external workspace for
   sensitive estates.
6. Review MCP server identity, endpoint, permissions, authentication, data
   handling and organisational approval before enabling optional servers.
7. Never use `git add -f` on customer paths. Store any customer-maintained
   decisions or outputs in an approved private repository, not this toolkit.
8. Follow organisational retention, residency, model and incident-response
   policies. Remove customer content from local session history according to
   those policies.

Verify the current Copilot data-handling and content-exclusion terms of your
provider and organisation before processing customer information.
