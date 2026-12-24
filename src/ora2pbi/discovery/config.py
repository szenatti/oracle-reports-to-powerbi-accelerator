"""Local discovery settings and report-level decision overrides."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator


class DiscoveryOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    action: Literal["include", "exclude", "flag"]
    reason: str = Field(min_length=1)

    @field_validator("path")
    @classmethod
    def require_relative_path(cls, value: str) -> str:
        normalized = value.replace("\\", "/")
        if normalized.startswith("/") or ".." in normalized.split("/"):
            raise ValueError("discovery override path must be relative to input/")
        return normalized


class DiscoveryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    near_duplicate_threshold: float = Field(default=0.9, gt=0, le=1)
    max_similarity_bytes: int = Field(default=1_048_576, ge=1024, le=16_777_216)
    max_xml_bytes: int = Field(default=16_777_216, ge=1024, le=134_217_728)
    max_xml_depth: int = Field(default=128, ge=8, le=256)
    overrides: list[DiscoveryOverride] = Field(default_factory=list)

    @field_validator("overrides")
    @classmethod
    def require_unique_override_paths(
        cls, values: list[DiscoveryOverride]
    ) -> list[DiscoveryOverride]:
        paths = [item.path.casefold() for item in values]
        if len(paths) != len(set(paths)):
            raise ValueError("discovery override paths must be unique")
        return values


def load_discovery_config(path: Path) -> DiscoveryConfig:
    if not path.exists():
        return DiscoveryConfig()
    try:
        with path.open(encoding="utf-8") as stream:
            data = yaml.safe_load(stream)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ValueError(f"Unable to read discovery configuration {path.name}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Discovery configuration {path.name} must contain an object")
    return DiscoveryConfig.model_validate(data)
