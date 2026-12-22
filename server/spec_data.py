"""Thin re-export wrapper over openround_core.contracts."""

from __future__ import annotations

from openround_core.contracts import (
    AUTHORING_GUIDELINES,
    DIFFICULTY_CALIBRATION,
    IGNORED_DIRECTORIES,
    IGNORED_SECRET_PATTERNS,
    LIMITS,
    MANIFEST_SCHEMA,
    REQUIRED_FILES,
    TEMPLATES,
    get_spec_payload,
)

__all__ = [
    "AUTHORING_GUIDELINES",
    "DIFFICULTY_CALIBRATION",
    "IGNORED_DIRECTORIES",
    "IGNORED_SECRET_PATTERNS",
    "LIMITS",
    "MANIFEST_SCHEMA",
    "REQUIRED_FILES",
    "TEMPLATES",
    "get_spec_payload",
]
