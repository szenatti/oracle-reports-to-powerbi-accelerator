"""Regenerate the checked-in example reports and Power BI projects from the synthetic examples."""

from __future__ import annotations

import hashlib
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

EXAMPLES = ROOT / "examples"


def example_reports() -> dict[str, bytes]:
    """Return each example file path, relative to ``examples/``, and its bytes."""
    from ora2pbi.crd.xml_to_crd import convert_xml_to_crd, load_crd
    from ora2pbi.discovery.catalog import build_catalogue
    from ora2pbi.discovery.config import DiscoveryConfig
    from ora2pbi.generators.pbip import generate_pbip
    from ora2pbi.generators.rdl import generate_rdl

    source = EXAMPLES / "oracle-reports" / "simple-tabular.xml"
    simple = convert_xml_to_crd(
        source,
        "RPT-0001",
        f"oracle-reports/{source.name}",
        "xml",
        hashlib.sha256(source.read_bytes()).hexdigest(),
        DiscoveryConfig(),
        build_catalogue(EXAMPLES / "database-schema"),
    )
    complete = load_crd(ROOT / "tests" / "fixtures" / "phase4-complete.crd.json")
    files = {
        "paginated-reports/simple-tabular.rdl": generate_rdl(simple).rdl,
        "paginated-reports/phase4-complete.rdl": generate_rdl(complete).rdl,
    }
    for name, crd in (("simple-tabular", simple), ("phase4-complete", complete)):
        for relative, content in generate_pbip(crd, name).files.items():
            files[f"powerbi-projects/{name}/{relative}"] = content
    return files


def main() -> None:
    # Projects are folders; remove them first so that no stale file remains.
    shutil.rmtree(EXAMPLES / "powerbi-projects", ignore_errors=True)
    for relative_path, content in example_reports().items():
        target = EXAMPLES / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


if __name__ == "__main__":
    main()
