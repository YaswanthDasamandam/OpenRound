"""Single source of truth loader and validator for OpenRound contracts."""

from __future__ import annotations

import copy
import fnmatch
import json
import ntpath
import re
from pathlib import Path, PurePosixPath
from typing import Any, Callable

_SPEC_PATH = Path(__file__).resolve().parent.parent / "contracts" / "spec.json"
_RAW_SPEC: dict[str, Any] = json.loads(_SPEC_PATH.read_text(encoding="utf-8"))

REQUIRED_FILES: list[str] = list(_RAW_SPEC["required_files"])
LIMITS: dict[str, int] = dict(_RAW_SPEC["limits"])
IGNORED_DIRECTORIES: list[str] = list(_RAW_SPEC["ignored_directories"])
IGNORED_SECRET_FILES: list[str] = list(_RAW_SPEC["ignored_secret_files"])
IGNORED_SECRET_SUFFIXES: list[str] = list(_RAW_SPEC["ignored_secret_suffixes"])
IGNORED_SECRET_PATTERNS: list[str] = list(_RAW_SPEC["ignored_secret_patterns"])
DIFFICULTY_CALIBRATION: dict[str, Any] = copy.deepcopy(_RAW_SPEC["difficulty_calibration"])
AUTHORING_GUIDELINES: dict[str, Any] = copy.deepcopy(_RAW_SPEC["authoring_guidelines"])
MANIFEST_SCHEMA: dict[str, Any] = copy.deepcopy(_RAW_SPEC["manifest_schema"])
TEMPLATES: dict[str, str] = dict(_RAW_SPEC["templates"])

FORBIDDEN_ARCHIVE_DIRS: frozenset[str] = frozenset(IGNORED_DIRECTORIES)
FORBIDDEN_ARCHIVE_FILES: frozenset[str] = frozenset(IGNORED_SECRET_FILES)
FORBIDDEN_ARCHIVE_SUFFIXES: tuple[str, ...] = tuple(IGNORED_SECRET_SUFFIXES)


def get_spec_payload() -> dict[str, Any]:
    """Return a fresh copy of the canonical spec payload."""
    return copy.deepcopy(_RAW_SPEC)


def normalize_rel_parts(raw_name: str, *, allow_root_dot: bool = False) -> list[str] | None:
    """Validate and split a relative path into safe components without traversal."""
    if not raw_name or "\x00" in raw_name:
        raise ValueError("Path contains empty or NUL segment")
    if raw_name.startswith(("/", "\\")):
        raise ValueError(f"Absolute path not allowed: {raw_name}")
    drive, _ = ntpath.splitdrive(raw_name)
    if drive:
        raise ValueError(f"Drive-qualified path not allowed: {raw_name}")

    parts = [p for p in re.split(r"[\\/]+", raw_name) if p != ""]
    while parts and parts[0] == ".":
        parts.pop(0)

    if not parts:
        if allow_root_dot:
            return None
        raise ValueError("Path resolves to empty root")

    for part in parts:
        if part in (".", ".."):
            raise ValueError(f"Path traversal segment not allowed: {raw_name}")
    return parts


def check_forbidden_archive_parts(
    parts: list[str],
    raw_name: str,
    *,
    is_dir: bool = False,
) -> None:
    """Raise PermissionError if any path segment matches forbidden directories or secret patterns."""
    dir_parts = parts if is_dir else parts[:-1]
    for part in dir_parts:
        if part in FORBIDDEN_ARCHIVE_DIRS:
            raise PermissionError(f"Forbidden directory '{part}' in archive: {raw_name}")
    if is_dir:
        return
    filename = parts[-1]
    if filename in FORBIDDEN_ARCHIVE_FILES or filename.endswith(FORBIDDEN_ARCHIVE_SUFFIXES):
        raise PermissionError(f"Forbidden secret file '{filename}' in archive: {raw_name}")
    for pattern in IGNORED_SECRET_PATTERNS:
        if fnmatch.fnmatch(filename, pattern):
            raise PermissionError(f"Forbidden secret file '{filename}' matching '{pattern}' in archive: {raw_name}")


def validate_manifest_dict(
    manifest: Any,
    *,
    file_exists: Callable[[str], bool] | None = None,
    dir_has_files: Callable[[str], tuple[bool, list[str]]] | None = None,
    schema: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None, list[str]]:
    """Validate an openround.json dict against MANIFEST_SCHEMA and optional filesystem checks."""
    active_schema = schema or MANIFEST_SCHEMA
    if not isinstance(manifest, dict):
        return None, "INVALID_MANIFEST", ["openround.json must be a JSON object"]

    props: dict[str, Any] = active_schema["properties"]
    required_keys = set(active_schema["required"])
    allowed_keys = set(props.keys())
    keys = set(manifest.keys())

    errors: list[str] = []
    missing_keys = sorted(required_keys - keys)
    if missing_keys:
        errors.append(f"Missing required manifest field(s): {', '.join(missing_keys)}")

    extra_keys = sorted(keys - allowed_keys)
    if extra_keys:
        errors.append(f"Unknown extra manifest field(s) not allowed: {', '.join(extra_keys)}")

    title = manifest.get("title")
    if "title" in manifest:
        t_rule = props["title"]
        if not isinstance(title, str) or len(title.strip()) < t_rule["minLength"] or len(title) > t_rule["maxLength"]:
            errors.append(f"'title' must be a string with length {t_rule['minLength']}..{t_rule['maxLength']}")

    difficulty = manifest.get("difficulty")
    if "difficulty" in manifest and difficulty not in props["difficulty"]["enum"]:
        errors.append(f"'difficulty' must be one of: {', '.join(props['difficulty']['enum'])}")

    time_limit = manifest.get("time_limit_minutes")
    if "time_limit_minutes" in manifest:
        tl_rule = props["time_limit_minutes"]
        if (
            isinstance(time_limit, bool)
            or not isinstance(time_limit, int)
            or not (tl_rule["minimum"] <= time_limit <= tl_rule["maximum"])
        ):
            errors.append(f"'time_limit_minutes' must be an integer between {tl_rule['minimum']} and {tl_rule['maximum']}")

    tags = manifest.get("tags")
    if "tags" in manifest:
        tags_rule = props["tags"]
        max_tag_len = tags_rule["items"]["maxLength"]
        if not isinstance(tags, list) or not (tags_rule["minItems"] <= len(tags) <= tags_rule["maxItems"]):
            errors.append(f"'tags' must be a list of {tags_rule['minItems']}..{tags_rule['maxItems']} strings")
        elif any(not isinstance(t, str) or not t.strip() or len(t) > max_tag_len for t in tags):
            errors.append(f"Every item in 'tags' must be a non-empty string (<= {max_tag_len} chars)")

    normalized = dict(manifest)
    docker_cfg = manifest.get("docker")
    if "docker" in manifest:
        if not isinstance(docker_cfg, dict):
            errors.append("'docker' must be an object with either 'image' or 'dockerfile'")
        else:
            unknown_docker = sorted(set(docker_cfg.keys()) - {"image", "dockerfile"})
            if unknown_docker:
                errors.append(f"Unknown extra 'docker' field(s): {', '.join(unknown_docker)}")
            has_image = "image" in docker_cfg
            has_dockerfile = "dockerfile" in docker_cfg
            if has_image == has_dockerfile:
                errors.append("'docker' must specify exactly one of 'image' or 'dockerfile'")
            elif has_image:
                img_val = docker_cfg["image"]
                if not isinstance(img_val, str) or not img_val.strip() or img_val.strip().startswith("-") or any(c.isspace() for c in img_val.strip()):
                    errors.append("'docker.image' must be a valid non-empty image reference without spaces or leading '-'")
                else:
                    normalized["docker"] = {"image": img_val.strip()}
            else:
                df_val = docker_cfg["dockerfile"]
                if not isinstance(df_val, str) or not df_val.strip():
                    errors.append("'docker.dockerfile' must be a non-empty relative path string")
                else:
                    try:
                        df_parts = normalize_rel_parts(df_val, allow_root_dot=False)
                        df_norm = PurePosixPath(*df_parts).as_posix()
                        normalized["docker"] = {"dockerfile": df_norm}
                        if file_exists is not None and not file_exists(df_norm):
                            errors.append(f"File declared in 'docker.dockerfile' does not exist: {df_val}")
                    except ValueError as exc:
                        errors.append(f"Invalid path in 'docker.dockerfile': {exc}")

    for cmd_field in ("setup_command", "test_command"):
        if cmd_field in manifest:
            cmd_val = manifest[cmd_field]
            max_len = props[cmd_field]["maxLength"]
            if not isinstance(cmd_val, str) or not cmd_val.strip() or len(cmd_val) > max_len:
                errors.append(f"'{cmd_field}' must be a non-empty string (<= {max_len} chars)")

    if "run_command" in manifest:
        run_cmd = manifest["run_command"]
        max_len = props["run_command"]["maxLength"]
        if not isinstance(run_cmd, str) or not run_cmd.strip() or len(run_cmd) > max_len:
            errors.append(f"'run_command' must be a non-empty string (<= {max_len} chars)")

    locked_norm: set[str] = set()
    locked_normalized_list: list[str] = []
    locked = manifest.get("locked_test_files")
    if "locked_test_files" in manifest:
        if not isinstance(locked, list) or len(locked) < 1:
            errors.append("'locked_test_files' must be a non-empty list of relative file paths")
        else:
            for item in locked:
                if not isinstance(item, str) or not item.strip():
                    errors.append("'locked_test_files' entries must be non-empty relative path strings")
                    continue
                try:
                    parts = normalize_rel_parts(item, allow_root_dot=False)
                    norm = PurePosixPath(*parts).as_posix()
                    if norm not in locked_norm:
                        locked_norm.add(norm)
                        locked_normalized_list.append(norm)
                    if file_exists is not None and not file_exists(norm):
                        errors.append(f"File declared in 'locked_test_files' does not exist: {item}")
                except ValueError as exc:
                    errors.append(f"Invalid path in 'locked_test_files': {exc}")
            if locked_normalized_list:
                normalized["locked_test_files"] = locked_normalized_list

    expected_outcome = manifest.get("expected_starter_outcome")
    if "expected_starter_outcome" in manifest and expected_outcome not in props["expected_starter_outcome"]["enum"]:
        errors.append("'expected_starter_outcome' must be 'fail' or 'pass'")

    timeout_sec = manifest.get("timeout_sec")
    if "timeout_sec" in manifest:
        to_rule = props["timeout_sec"]
        if (
            isinstance(timeout_sec, bool)
            or not isinstance(timeout_sec, int)
            or not (to_rule["minimum"] <= timeout_sec <= to_rule["maximum"])
        ):
            errors.append(f"'timeout_sec' must be an integer between {to_rule['minimum']} and {to_rule['maximum']}")

    if "reference_solution_dir" in manifest:
        ref_val = manifest["reference_solution_dir"]
        if not isinstance(ref_val, str) or not ref_val.strip():
            errors.append("'reference_solution_dir' must be a non-empty relative directory path string")
        else:
            try:
                ref_parts = normalize_rel_parts(ref_val, allow_root_dot=False)
                ref_norm = PurePosixPath(*ref_parts).as_posix()
                normalized["reference_solution_dir"] = ref_norm
                if dir_has_files is not None:
                    has_files, rel_overlay_files = dir_has_files(ref_norm)
                    if not has_files:
                        errors.append(f"Directory declared in 'reference_solution_dir' does not exist or is empty: {ref_val}")
                    else:
                        for rel_overlay in rel_overlay_files:
                            if rel_overlay in locked_norm:
                                errors.append(f"'reference_solution_dir' must not overwrite locked test file: {rel_overlay}")
            except ValueError as exc:
                errors.append(f"Invalid path in 'reference_solution_dir': {exc}")

    if errors:
        return normalized, "INVALID_MANIFEST", errors
    return normalized, None, []
