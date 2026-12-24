# Security policy

## Reporting a vulnerability

Do not report security vulnerabilities in public issues. Report them privately
with GitHub's form: open this repository's **Security** tab and choose
[**Report a vulnerability**](../../security/advisories/new). Only the
maintainers can see the report.

Describe the problem and how to reproduce it with a synthetic report. Do not
include customer reports, database exports, credentials or other confidential
data. Security fixes are made on `main`; there are no maintained older
versions.

If the form is not available, open an issue that says only that you have a
security report to share, without any details, and wait for a private channel.

## Scope and current controls

The repository includes Git ignore rules, an installable local pre-commit
protection hook, `ora2pbi security verify`, and a CI customer-data guard that
applies the hook's rules to every tracked file. These
checks are defence in depth; they do not replace operating-system access
controls, code review, GitHub secret scanning or customer governance. A hook
can be bypassed, and CI checks run only after a push.

Report files are treated as untrusted: their text is escaped before it is
written into generated expressions, Power Query, DAX, scripts and model files.
A way around that is a vulnerability, so please report it.

Customer report files and generated output must remain in a private local
workspace. The tracked `input/` and `output/` paths contain empty placeholders
only. Review [Security and privacy](docs/security-and-privacy.md) before adding
any customer content.
