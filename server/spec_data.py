"""OpenRound assessment specification, limits, ignore rules, and templates."""

from __future__ import annotations

import copy
from typing import Any

REQUIRED_FILES: list[str] = [
    "openround.json",
    "README.md",
    "evaluation.md",
]

LIMITS: dict[str, int] = {
    "max_compressed_size_mb": 50,
    "max_compressed_size_bytes": 52428800,
    "max_files": 5000,
    "max_single_file_mb": 5,
    "max_single_file_bytes": 5242880,
    "max_timeout_sec": 300,
}

IGNORED_DIRECTORIES: list[str] = [
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
    ".next",
    ".turbo",
    "coverage",
]

IGNORED_SECRET_PATTERNS: list[str] = [
    ".env",
    ".env.local",
    ".env.development",
    ".env.production",
    ".env.test",
    "*.pem",
    "*.key",
    "id_rsa",
    "id_ed25519",
]

MANIFEST_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "OpenRoundAssessmentManifest",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "title",
        "difficulty",
        "time_limit_minutes",
        "tags",
        "docker",
        "setup_command",
        "test_command",
        "locked_test_files",
        "expected_starter_outcome",
        "timeout_sec",
    ],
    "properties": {
        "title": {"type": "string", "minLength": 5, "maxLength": 120},
        "difficulty": {"type": "string", "enum": ["easy", "medium", "hard"]},
        "time_limit_minutes": {"type": "integer", "minimum": 15, "maximum": 240},
        "tags": {
            "type": "array",
            "minItems": 1,
            "maxItems": 12,
            "items": {"type": "string", "minLength": 1, "maxLength": 40},
        },
        "docker": {
            "type": "object",
            "additionalProperties": False,
            "description": "Specify either a prebuilt image name OR a relative Dockerfile path inside the folder.",
            "oneOf": [{"required": ["image"]}, {"required": ["dockerfile"]}],
            "properties": {
                "image": {"type": "string", "minLength": 1},
                "dockerfile": {"type": "string", "minLength": 1},
            },
        },
        "setup_command": {"type": "string", "minLength": 1, "maxLength": 500},
        "run_command": {"type": "string", "maxLength": 500},
        "test_command": {"type": "string", "minLength": 1, "maxLength": 500},
        "locked_test_files": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string", "minLength": 1},
        },
        "expected_starter_outcome": {"type": "string", "enum": ["fail", "pass"]},
        "reference_solution_dir": {
            "type": "string",
            "minLength": 1,
            "description": "Optional relative folder containing working reference solution files to verify solvability (0% -> 100%). Stripped from candidate bundle.",
        },
        "timeout_sec": {"type": "integer", "minimum": 10, "maximum": 300},
    },
}

TEMPLATES: dict[str, str] = {
    "readme_markdown": """# Assessment Title

## Overview
Describe the problem domain, existing codebase, and what the candidate needs to implement or fix.

## Getting Started
```bash
# Setup dependencies
<setup_command>

# Run the test suite
<test_command>
```

## Requirements
- Requirement 1
- Requirement 2

## Constraints
- Do not modify files listed in `locked_test_files`.
- Keep changes clean, tested, and well-structured.
""",
    "evaluation_markdown": """# Evaluator Guide (Internal Only — Stripped from Candidate Workspace)

## Problem Intent
Explain what this assessment evaluates (e.g., concurrency, API design, bug diagnosis, edge-case handling).

## Reference Solution Approach
1. Key files to modify and why.
2. Expected edge cases candidates should handle.

## Grading Rubric
- **Correctness (60%):** All locked tests pass without modifying locked test files.
- **Edge Cases & Resilience (25%):** Handles invalid inputs, retries, or boundary conditions cleanly.
- **Code Quality (15%):** Clear structure, error handling, and maintainability.
""",
}


def get_spec_payload() -> dict[str, Any]:
    """Return the full assessment specification payload for MCP and Web clients."""
    return {
        "required_files": list(REQUIRED_FILES),
        "limits": dict(LIMITS),
        "ignored_directories": list(IGNORED_DIRECTORIES),
        "ignored_secret_patterns": list(IGNORED_SECRET_PATTERNS),
        "manifest_schema": copy.deepcopy(MANIFEST_SCHEMA),
        "templates": dict(TEMPLATES),
    }
