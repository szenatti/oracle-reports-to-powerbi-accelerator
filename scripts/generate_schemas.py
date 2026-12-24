"""Regenerate checked-in configuration, register, inventory, CRD, planning and trace schemas."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ora2pbi.config import generated_schemas  # noqa: E402
from ora2pbi.register import register_json_schema  # noqa: E402


def schema_documents() -> dict[str, str]:
    """Return each checked-in schema path, relative to ``schemas/``, and its JSON text."""
    from ora2pbi.assessment.engine import AssessmentResult
    from ora2pbi.conversion.models import ConversionTrace, ProjectTrace
    from ora2pbi.crd.models import CommonReportDefinition
    from ora2pbi.discovery.models import InventoryDocument
    from ora2pbi.planning.models import MigrationPlan

    schemas: dict[str, dict[str, Any]] = {
        f"config/{name}": schema for name, schema in generated_schemas().items()
    }
    schemas["register/migration-register.schema.json"] = register_json_schema()
    schemas["inventory/inventory.schema.json"] = InventoryDocument.model_json_schema()
    schemas["crd/crd.schema.json"] = CommonReportDefinition.model_json_schema()
    schemas["assessment/assessment.schema.json"] = AssessmentResult.model_json_schema()
    schemas["planning/plan.schema.json"] = MigrationPlan.model_json_schema()
    schemas["conversion/trace.schema.json"] = ConversionTrace.model_json_schema()
    schemas["conversion/project-trace.schema.json"] = ProjectTrace.model_json_schema()
    return {
        path: json.dumps(schema, indent=2, sort_keys=True) + "\n"
        for path, schema in schemas.items()
    }


def main() -> None:
    for relative_path, text in schema_documents().items():
        target = ROOT / "schemas" / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
