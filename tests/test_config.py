from __future__ import annotations

from pathlib import Path

from ora2pbi.config import (
    DatabaseStrategy,
    ReportTarget,
    load_migration_config,
)

ROOT = Path(__file__).resolve().parents[1]


def test_examples_load_as_safe_defaults() -> None:
    migration = load_migration_config(ROOT / "config" / "migration.example.yaml")

    assert migration.database.strategy is None
    assert migration.targets.default is None


def test_migration_configuration_accepts_approved_targets(tmp_path: Path) -> None:
    strategies = (
        "oracle-retained",
        "azure-sql-mi",
        "azure-sql-db",
        "fabric-warehouse",
        "fabric-lakehouse",
        "offline-assessment",
    )
    targets = ("paginated", "interactive", "both")

    for strategy in strategies:
        for target in targets:
            path = tmp_path / "migration.yaml"
            path.write_text(
                f"version: 1\ndatabase:\n  strategy: {strategy}\ntargets:\n  default: {target}\n",
                encoding="utf-8",
            )
            config = load_migration_config(path)
            assert config.database.strategy is DatabaseStrategy(strategy)
            assert config.targets.default is ReportTarget(target)


def test_retired_settings_still_load(tmp_path: Path) -> None:
    path = tmp_path / "migration.yaml"
    path.write_text(
        "version: 1\n"
        "database:\n"
        "  strategy: oracle-retained\n"
        "  online: true\n"
        "environments:\n"
        "  - name: dev\n"
        "ai:\n"
        "  access: code\n"
        "  pseudonymise: true\n"
        "  approval: null\n",
        encoding="utf-8",
    )

    config = load_migration_config(path)

    assert config.database.strategy is DatabaseStrategy.ORACLE_RETAINED
    assert "ai" not in config.model_dump()
