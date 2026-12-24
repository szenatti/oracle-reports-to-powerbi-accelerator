"""Download Microsoft's RDL 2016/01 schema for local static checks.

The schema is published in the MS-RDL open specification. This script extracts
it from that page, removes one attribute that stops it compiling, confirms that
it accepts the example report, and stores it under ``.ora2pbi/rdl/``. The file
is Microsoft's copyright: it is used for local validation only, is ignored by
Git and must not be committed or redistributed.

Usage: python scripts/setup/fetch_rdl_schema.py [--from-file PATH] [--output PATH]
"""

from __future__ import annotations

import argparse
import html
import os
import re
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE_URL = (
    "https://learn.microsoft.com/en-us/openspecs/sql_server_protocols/ms-rdl/"
    "52ce3983-2bfc-4e72-9359-42aaf5fe4509"
)
DEFAULT_OUTPUT = ROOT / ".ora2pbi" / "rdl" / "ReportDefinition-2016-01.xsd"
EXAMPLE_REPORT = ROOT / "examples" / "paginated-reports" / "simple-tabular.rdl"
TARGET_NAMESPACE = (
    'targetNamespace="http://schemas.microsoft.com/sqlserver/reporting/2016/01/reportdefinition"'
)
# The published schema declares a default namespace on this element, which
# schema processors reject; removing it leaves the element's type unchanged.
_AUTHORING_METADATA_NAMESPACE = re.compile(
    r'(<xsd:element name="AuthoringMetadata"[^>]*?)\s+xmlns="[^"]*"'
)


def extract_schema(document: str) -> str:
    """Return the RDL XSD from the MS-RDL page, or from a raw XSD, with the patch applied."""
    candidates = [document]
    for block in re.findall(r"<pre[^>]*>(.*?)</pre>", document, flags=re.DOTALL):
        # The page indents with non-breaking spaces, which XML does not treat as space.
        text = html.unescape(re.sub(r"<[^>]+>", "", block)).replace("\u00a0", " ")
        candidates.append(text)
    for candidate in candidates:
        start = candidate.find("<?xml")
        end = candidate.find("</xsd:schema>")
        if start >= 0 and end > start and TARGET_NAMESPACE in candidate[start:end]:
            schema = candidate[start : end + len("</xsd:schema>")] + "\n"
            return _AUTHORING_METADATA_NAMESPACE.sub(r"\1", schema)
    raise ValueError("The RDL 2016/01 schema was not found in the source")


def _verify(schema_text: str) -> None:
    from lxml import etree

    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    try:
        schema = etree.XMLSchema(etree.fromstring(schema_text.encode("utf-8"), parser=parser))
    except (etree.XMLSyntaxError, etree.XMLSchemaParseError) as exc:
        raise ValueError("The extracted schema does not compile") from exc
    if EXAMPLE_REPORT.is_file():
        report = etree.parse(str(EXAMPLE_REPORT), parser=parser)
        if not schema.validate(report):
            raise ValueError("The extracted schema rejects the example report")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--from-file", type=Path, help="A saved MS-RDL page or XSD file.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    arguments = parser.parse_args(argv)
    try:
        if arguments.from_file is not None:
            document = arguments.from_file.read_text(encoding="utf-8")
        else:
            request = urllib.request.Request(SOURCE_URL, headers={"User-Agent": "ora2pbi-setup"})
            with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
                document = response.read().decode("utf-8")
        schema_text = extract_schema(document)
        _verify(schema_text)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"RDL schema not installed: {exc}", file=sys.stderr)
        return 1
    output: Path = arguments.output
    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".rdl-schema-", dir=output.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(schema_text)
        os.replace(temporary, output)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    print(f"Installed the RDL 2016/01 schema for local checks: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
