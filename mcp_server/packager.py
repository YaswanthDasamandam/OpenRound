"""Deterministic assessment folder filter, validator, and .tar.gz packager."""

from __future__ import annotations

import fnmatch
import gzip
import hashlib
import io
import json
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openround_core.contracts import (
    IGNORED_DIRECTORIES,
    IGNORED_SECRET_FILES,
    IGNORED_SECRET_PATTERNS,
    IGNORED_SECRET_SUFFIXES,
    LIMITS,
    REQUIRED_FILES as _CONTRACT_REQUIRED_FILES,
    validate_manifest_dict,
)

MAX_ARCHIVE_BYTES = LIMITS["max_compressed_size_bytes"]
MAX_UNCOMPRESSED_BYTES = LIMITS["max_uncompressed_size_bytes"]
MAX_FILE_BYTES = LIMITS["max_single_file_bytes"]
MAX_FILE_COUNT = LIMITS["max_files"]

REQUIRED_FILES = tuple(_CONTRACT_REQUIRED_FILES)
IGNORED_DIRS = frozenset(IGNORED_DIRECTORIES)
IGNORED_FILES = frozenset(IGNORED_SECRET_FILES)
IGNORED_SUFFIXES = frozenset(IGNORED_SECRET_SUFFIXES)


class PackageError(Exception):
    """Structured validation or packaging error."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_error_dict(self) -> dict:
        error: dict = {"code": self.code, "message": self.message}
        if self.details:
            error["details"] = self.details
        return {"error": error}


@dataclass(frozen=True)
class PackageResult:
    """Result of deterministically packaging an assessment folder."""

    archive_bytes: bytes
    sha256: str
    files_count: int
    compressed_size_bytes: int
    stripped_paths: list[str]
    title: str | None = None


@dataclass(frozen=True)
class _IgnoreRule:
    pattern: str
    dir_only: bool
    anchored: bool
    has_slash: bool
    negated: bool = False


def _load_ignore_rules(root: Path) -> list[_IgnoreRule]:
    rules: list[_IgnoreRule] = []
    for filename in (".gitignore", ".openroundignore"):
        ignore_file = root / filename
        if not ignore_file.is_file() or ignore_file.is_symlink():
            continue
        try:
            text = ignore_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            negated = line.startswith("!")
            if negated:
                line = line[1:].strip()
            dir_only = line.endswith("/")
            if dir_only:
                line = line.rstrip("/")
            anchored = line.startswith("/")
            if anchored:
                line = line.lstrip("/")
            if line:
                rules.append(
                    _IgnoreRule(
                        pattern=line,
                        dir_only=dir_only,
                        anchored=anchored,
                        has_slash="/" in line,
                        negated=negated,
                    )
                )
    return rules


def _matches_ignore_rules(rel_posix: str, name: str, is_dir: bool, rules: list[_IgnoreRule]) -> bool:
    ignored = False
    for rule in rules:
        if rule.dir_only and not is_dir:
            continue
        matched = (
            fnmatch.fnmatch(rel_posix, rule.pattern)
            if (rule.anchored or rule.has_slash)
            else (fnmatch.fnmatch(name, rule.pattern) or fnmatch.fnmatch(rel_posix, rule.pattern))
        )
        if matched:
            ignored = not rule.negated
    return ignored


def _is_ignored(rel_posix: str, name: str, is_dir: bool, rules: list[_IgnoreRule]) -> bool:
    if is_dir:
        if name in IGNORED_DIRS:
            return True
    else:
        if (
            name in IGNORED_FILES
            or any(name.endswith(suffix) for suffix in IGNORED_SUFFIXES)
            or any(fnmatch.fnmatch(name, pattern) for pattern in IGNORED_SECRET_PATTERNS)
        ):
            return True
    return _matches_ignore_rules(rel_posix, name, is_dir, rules)


def _validate_manifest(root: Path, filtered_files: set[str]) -> str | None:
    """Parse and validate openround.json locally using the canonical contract validator."""
    manifest_path = root / "openround.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageError("INVALID_MANIFEST", f"Failed to parse openround.json: {exc}") from exc

    def _file_exists(rel_posix: str) -> bool:
        return rel_posix in filtered_files

    def _dir_has_files(rel_posix: str) -> tuple[bool, list[str]]:
        prefix = f"{rel_posix.rstrip('/')}/"
        matches = [f[len(prefix) :] for f in filtered_files if f.startswith(prefix)]
        return len(matches) > 0, matches

    normalized, err_code, errors = validate_manifest_dict(
        manifest,
        file_exists=_file_exists,
        dir_has_files=_dir_has_files,
    )
    if err_code is not None:
        missing_locked = [e for e in errors if "locked_test_files" in e and "does not exist" in e]
        final_code = "MISSING_REQUIRED_FILE" if missing_locked and len(missing_locked) == len(errors) else err_code
        raise PackageError(final_code, "; ".join(errors), details={"errors": errors})
    title = normalized.get("title") if isinstance(normalized, dict) else None
    return title.strip() if isinstance(title, str) and title.strip() else None


def _collect_files(root: Path, rules: list[_IgnoreRule]) -> tuple[list[str], list[str]]:
    collected_files: list[str] = []
    stripped_paths: list[str] = []

    def _walk(current_dir: Path, rel_prefix: str) -> None:
        try:
            entries = sorted(current_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            raise PackageError("INVALID_FOLDER_PATH", f"Cannot read directory {current_dir}: {exc}") from exc

        for entry in entries:
            name = entry.name
            rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name
            if entry.is_symlink():
                stripped_paths.append(rel_posix)
                continue
            is_dir = entry.is_dir()
            if _is_ignored(rel_posix, name, is_dir, rules):
                stripped_paths.append(f"{rel_posix}/" if is_dir else rel_posix)
                continue
            if is_dir:
                _walk(entry, rel_posix)
            elif entry.is_file():
                collected_files.append(rel_posix)

    _walk(root, "")
    collected_files.sort()
    stripped_paths.sort()
    return collected_files, stripped_paths


def _build_deterministic_tar_gz(root: Path, rel_files: list[str]) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for rel_posix in rel_files:
                file_path = root / rel_posix
                data = file_path.read_bytes()
                st_mode = file_path.stat().st_mode
                tarinfo = tarfile.TarInfo(name=rel_posix)
                tarinfo.size = len(data)
                tarinfo.mtime = 0
                tarinfo.uid = 0
                tarinfo.gid = 0
                tarinfo.uname = ""
                tarinfo.gname = ""
                tarinfo.type = tarfile.REGTYPE
                is_exec = bool(st_mode & 0o111) or data.startswith(b"#!")
                tarinfo.mode = 0o755 if is_exec else 0o644
                tar.addfile(tarinfo, io.BytesIO(data))
    return buf.getvalue()


def package_folder(folder_path: str) -> PackageResult:
    """Validate, filter, and deterministically package an assessment folder."""
    if not isinstance(folder_path, str) or not folder_path.strip():
        raise PackageError("INVALID_FOLDER_PATH", "folder_path must be a non-empty directory path.")

    root = Path(folder_path).expanduser()
    if not root.exists() or not root.is_dir():
        raise PackageError("INVALID_FOLDER_PATH", f"Folder does not exist or is not a directory: {folder_path}")
    root = root.resolve()

    rules = _load_ignore_rules(root)
    rel_files, stripped_paths = _collect_files(root, rules)

    if len(rel_files) == 0:
        raise PackageError("EMPTY_FOLDER", "No files remain after applying ignore rules.")

    if len(rel_files) > MAX_FILE_COUNT:
        raise PackageError(
            "FILE_COUNT_EXCEEDED",
            f"Filtered folder contains {len(rel_files)} files, exceeding the {MAX_FILE_COUNT} limit.",
            details={"file_count": len(rel_files), "max_files": MAX_FILE_COUNT},
        )

    oversized: list[str] = []
    total_uncompressed = 0
    for rel_posix in rel_files:
        try:
            size = (root / rel_posix).stat().st_size
        except OSError as exc:
            raise PackageError("INVALID_FOLDER_PATH", f"Cannot stat file {rel_posix}: {exc}") from exc
        total_uncompressed += size
        if size > MAX_FILE_BYTES:
            oversized.append(f"{rel_posix} ({size} bytes)")

    if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
        raise PackageError(
            "SIZE_LIMIT_EXCEEDED",
            f"Uncompressed files total {total_uncompressed} bytes, exceeding the {MAX_UNCOMPRESSED_BYTES} byte limit.",
            details={"uncompressed_size_bytes": total_uncompressed, "max_uncompressed_size_bytes": MAX_UNCOMPRESSED_BYTES},
        )

    if oversized:
        raise PackageError(
            "SINGLE_FILE_TOO_LARGE",
            f"{len(oversized)} file(s) exceed the 5 MB ({MAX_FILE_BYTES} bytes) single-file limit.",
            details={"offending_paths": oversized},
        )

    filtered_set = set(rel_files)
    missing_required = [req for req in REQUIRED_FILES if req not in filtered_set]
    if missing_required:
        raise PackageError(
            "MISSING_REQUIRED_FILE",
            f"Missing required root file(s): {', '.join(missing_required)}",
            details={"missing_files": missing_required},
        )

    title = _validate_manifest(root, filtered_set)

    archive_bytes = _build_deterministic_tar_gz(root, rel_files)
    compressed_size = len(archive_bytes)
    if compressed_size > MAX_ARCHIVE_BYTES:
        raise PackageError(
            "SIZE_LIMIT_EXCEEDED",
            f"Compressed archive is {compressed_size} bytes, exceeding the {MAX_ARCHIVE_BYTES} byte (50 MB) cap.",
            details={"compressed_size_bytes": compressed_size, "max_compressed_size_bytes": MAX_ARCHIVE_BYTES},
        )

    sha256 = hashlib.sha256(archive_bytes).hexdigest()
    return PackageResult(
        archive_bytes=archive_bytes,
        sha256=sha256,
        files_count=len(rel_files),
        compressed_size_bytes=compressed_size,
        stripped_paths=stripped_paths,
        title=title,
    )
