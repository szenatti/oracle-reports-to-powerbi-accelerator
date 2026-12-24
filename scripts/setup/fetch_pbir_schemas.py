"""Download Microsoft's Power BI project JSON schemas for local static checks.

The PBIR, PBIP and semantic-model definition schemas are published in the
microsoft/json-schemas repository. This script downloads the schemas that the
generated projects declare, follows every ``$ref`` they make, and stores them
under ``.ora2pbi/pbir-schemas/``. The files are ignored by Git; they are used for
local validation only and are not committed or redistributed.

Usage: python scripts/setup/fetch_pbir_schemas.py [--output PATH]
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from ora2pbi.validation.pbip_checks import (  # noqa: E402
    DEFAULT_SCHEMA_FOLDER,
    SCHEMA_PREFIX,
    local_schema_path,
)

RAW_ROOT = "https://raw.githubusercontent.com/microsoft/json-schemas/main/"


def _references(value: Any) -> list[str]:
    if isinstance(value, dict):
        found = [value["$ref"]] if isinstance(value.get("$ref"), str) else []
        return found + [item for child in value.values() for item in _references(child)]
    if isinstance(value, list):
        return [item for child in value for item in _references(child)]
    return []


def _download(url: str) -> Any:
    raw = RAW_ROOT + url[len(SCHEMA_PREFIX) :]
    request = urllib.request.Request(raw, headers={"User-Agent": "ora2pbi-setup"})
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    from ora2pbi.generators.pbip import SCHEMAS

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, default=ROOT / DEFAULT_SCHEMA_FOLDER)
    arguments = parser.parse_args(argv)
    pending = sorted(set(SCHEMAS.values()))
    seen: set[str] = set()
    try:
        while pending:
            url = pending.pop()
            if url in seen:
                continue
            seen.add(url)
            if not url.startswith(SCHEMA_PREFIX):
                raise ValueError(f"Unexpected schema location: {url}")
            document = _download(url)
            target = local_schema_path(arguments.output, url)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8")
            for reference in _references(document):
                location = reference.split("#", 1)[0]
                if location:
                    pending.append(urllib.parse.urljoin(url, location))
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"Power BI project schemas not installed: {exc}", file=sys.stderr)
        return 1
    print(f"Installed {len(seen)} Power BI project schemas for local checks: {arguments.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
