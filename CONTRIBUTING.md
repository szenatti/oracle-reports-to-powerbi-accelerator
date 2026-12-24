# Contributing

Thank you for helping improve the Oracle Reports to Power BI migration
accelerator. Contributions of every size are welcome: bug reports, Oracle
Reports constructs the engine does not yet recognise, conversion fixes,
documentation and tests. Everyone taking part follows the
[code of conduct](CODE_OF_CONDUCT.md).

## Never share customer data

The toolkit runs on other organisations' reports, so one rule comes first:
**never put customer content in an issue, pull request, commit or discussion.**
That includes `.rdf` and Oracle Reports XML files, SQL and PL/SQL, database
exports, generated `.rdl` files and Power BI projects, migration reports,
screenshots of them, query results, credentials and customer or object names.

Reproduce a problem with a small **synthetic** report instead: invent the
report, query, table and column names, and keep only the Oracle construct that
causes the problem. The files in [examples/](examples/) and the fixtures in
[tests/](tests/) show the style. The pre-commit hook and the customer-data CI
check block the most common mistakes, but they are guardrails, not a
guarantee; check your changes yourself. Both allow only the kinds of file each
folder is expected to hold, and example reports must have a name that starts
with `SYNTHETIC`. If your change needs a new kind of file, add it to
[`protection.py`](src/ora2pbi/protection.py) in the same pull request.

Report security problems privately, as described in [SECURITY.md](SECURITY.md),
not in public issues.

## Reporting a problem

Open an issue with the problem report form, which asks for:

- what you ran (the agent prompt or `ora2pbi` command) and on which operating
  system;
- what happened, with the finding or reason codes from the engine's output,
  for example `QUERY_NOT_PARSED` or `PBIR_FIELD_UNRESOLVED`;
- what you expected;
- a synthetic report that reproduces it, if you can make one.

The reason codes are listed in
[Paginated conversion](docs/paginated-conversion.md#findings) and
[Power BI project conversion](docs/powerbi-project-conversion.md#findings).

## Setting up

You need Git; the bootstrap script installs `uv`, Python 3.12 and the
development tools:

```sh
sh scripts/setup/bootstrap.sh                                     # macOS and Linux
powershell -ExecutionPolicy Bypass -File scripts\setup\bootstrap.ps1    # Windows
```

It also installs the pre-commit hook that blocks customer files. See the
[user guide](docs/user-guide.md#2-set-up) for details.

## Making a change

1. Create a branch from `main`.
2. **Fix the engine, not the output.** When a converted report is wrong, change
   the generator or parser and add a regression test with a synthetic report
   that shows the pattern. Never hand-edit generated reports to work around a
   gap.
3. **Keep the engine deterministic.** The same input must give byte-identical
   output. Prefer refusing a construct, with a visible placeholder and a
   finding, to guessing its meaning.
4. **Support every platform.** The engine must run on Windows, macOS and
   Linux. Scripts need a Bash version and a PowerShell version that works in
   both Windows PowerShell 5.1 and PowerShell 7.
5. **Regenerate checked-in files** after changing the Pydantic models or a
   generator:

   ```sh
   uv run python scripts/generate_schemas.py
   uv run python scripts/generate_example_reports.py
   ```

6. **Update the documentation** that describes the behaviour you changed: the
   guides in [docs/](docs/), the [README](README.md), and the Copilot agent,
   instructions and skill under [.github/](.github/). Write in British
   English, and mark claims about Microsoft or Oracle products as unverified
   unless an official source supports them; link the source when it does.
7. **Run the checks** that CI runs:

   ```sh
   uv run ruff check .
   uv run mypy src
   uv run pytest
   ```

8. Open a pull request that explains the problem, the change and how you
   tested it. Keep it focused on one change.

## Licence

By contributing, you agree that your contribution is licensed under the
project's [MIT licence](LICENSE).
