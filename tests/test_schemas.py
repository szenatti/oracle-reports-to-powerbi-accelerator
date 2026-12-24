from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = ROOT / "schemas"


def test_every_checked_in_schema_matches_its_generated_model() -> None:
    spec = importlib.util.spec_from_file_location(
        "generate_schemas", ROOT / "scripts" / "generate_schemas.py"
    )
    assert spec is not None and spec.loader is not None
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)

    expected = generator.schema_documents()
    checked_in = {
        path.relative_to(SCHEMAS).as_posix(): path.read_text(encoding="utf-8")
        for path in SCHEMAS.rglob("*.schema.json")
    }

    assert set(checked_in) == set(expected), "Schema files differ from scripts/generate_schemas.py"
    stale = sorted(path for path, text in expected.items() if checked_in[path] != text)
    assert not stale, f"Regenerate with python scripts/generate_schemas.py: {stale}"
