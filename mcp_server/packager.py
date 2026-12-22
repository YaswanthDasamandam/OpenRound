"""Deterministic assessment folder filter, validator, and .tar.gz packager."""

from __future__ import annotations

import fnmatch
import gzip
import hashlib
import io
import json
import os
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MAX_ARCHIVE_BYTES = 50 * 1024 * 1024  # 52,428,800 bytes
MAX_FILE_BYTES = 5 * 1024 * 1024      # 5,242,880 bytes
MAX_FILE_COUNT = 5000

REQUIRED_FILES = ("openround.json", "README.md", "evaluation.md")

IGNORED_DIRS = frozenset({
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
})

IGNORED_FILES = frozenset({
    ".env",
    ".env.local",
    ".env.development",
    ".env.production",
    ".env.test",
    "id_rsa",
    "id_ed25519",
})

IGNORED_SUFFIXES = frozenset({".pem", ".key"})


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
        """Return a JSON-serializable error payload."""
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


@dataclass(frozen=True)
class _IgnoreRule:
    """A parsed .gitignore / .openroundignore glob rule."""

    pattern: str
    dir_only: bool
    anchored: bool
    has_slash: bool


def _load_ignore_rules(root: Path) -> list[_IgnoreRule]:
    """Parse .gitignore and .openroundignore at folder root."""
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
            if not line or line.startswith("#") or line.startswith("!"):
                continue
            dir_only = line.endswith("/")
            if dir_only:
                line = line.rstrip("/")
            anchored = line.startswith("/")
            if anchored:
                line = line.lstrip("/")
            if not line:
                continue
            rules.append(
                _IgnoreRule(
                    pattern=line,
                    dir_only=dir_only,
                    anchored=anchored,
                    has_slash="/" in line,
                )
            )
    return rules


def _matches_ignore_rules(
    rel_posix: str,
    name: str,
    is_dir: bool,
    rules: list[_IgnoreRule],
) -> bool:
    """Check whether a relative POSIX path matches any ignore rule."""
    for rule in rules:
        if rule.dir_only and not is_dir:
            continue
        if rule.anchored or rule.has_slash:
            if fnmatch.fnmatch(rel_posix, rule.pattern):
                return True
        else:
            if fnmatch.fnmatch(name, rule.pattern) or fnmatch.fnmatch(rel_posix, rule.pattern):
                return True
    return False


def _is_ignored(
    rel_posix: str,
    name: str,
    is_dir: bool,
    rules: list[_IgnoreRule],
) -> bool:
    """Check built-in ignore sets and custom ignore rules."""
    if is_dir:
        if name in IGNORED_DIRS:
            return True
    else:
        if name in IGNORED_FILES:
            return True
        if any(name.endswith(suffix) for suffix in IGNORED_SUFFIXES):
            return True
    return _matches_ignore_rules(rel_posix, name, is_dir, rules)


def _normalize_manifest_rel_path(raw_path: str) -> str:
    """Normalize and validate a relative POSIX path from openround.json."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise PackageError(
            "INVALID_MANIFEST",
            "locked_test_files entries must be non-empty relative paths.",
        )
    cleaned = raw_path.replace("\\", "/").strip()
    if cleaned.startswith("/"):
        raise PackageError(
            "INVALID_MANIFEST",
            f"locked_test_files path must be relative: {raw_path!r}",
        )
    posix = PurePosixPath(cleaned)
    if ".." in posix.parts or str(posix) in ("", "."):
        raise PackageError(
            "INVALID_MANIFEST",
            f"locked_test_files path cannot traverse outside folder: {raw_path!r}",
        )
    return posix.as_posix()


def _validate_manifest(root: Path, filtered_files: set[str]) -> None:
    """Parse openround.json and validate locked_test_files against filtered files."""
    manifest_path = root / "openround.json"
    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
        manifest = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageError(
            "INVALID_MANIFEST",
            f"Failed to parse openround.json: {exc}",
        ) from exc

    if not isinstance(manifest, dict):
        raise PackageError(
            "INVALID_MANIFEST",
            "openround.json must contain a JSON object.",
        )

    locked = manifest.get("locked_test_files")
    if not isinstance(locked, list) or len(locked) == 0:
        raise PackageError(
            "INVALID_MANIFEST",
            "openround.json 'locked_test_files' must be a non-empty array of relative file paths.",
        )

    missing_locked: list[str] = []
    for entry in locked:
        rel_path = _normalize_manifest_rel_path(entry)
        if rel_path not in filtered_files:
            missing_locked.append(rel_path)

    if missing_locked:
        raise PackageError(
            "MISSING_REQUIRED_FILE",
            f"Locked test file(s) missing from packaged folder: {', '.join(missing_locked)}",
            details={"missing_files": missing_locked},
        )


def _collect_files(root: Path, rules: list[_IgnoreRule]) -> tuple[list[str], list[str]]:
    """Walk root deterministically, returning (sorted_rel_files, sorted_stripped_paths)."""
    collected_files: list[str] = []
    stripped_paths: list[str] = []

    def _walk(current_dir: Path, rel_prefix: str) -> None:
        try:
            entries = sorted(current_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            raise PackageError(
                "INVALID_FOLDER_PATH",
                f"Cannot read directory {current_dir}: {exc}",
            ) from exc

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
    """Create a byte-for-byte deterministic .tar.gz archive in memory."""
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
                tarinfo.mode = 0o755 if (st_mode & 0o111) else 0o644
                tar.addfile(tarinfo, io.BytesIO(data))
    return buf.getvalue()


def package_folder(folder_path: str) -> PackageResult:
    """Validate, filter, and deterministically package an assessment folder."""
    if not isinstance(folder_path, str) or not folder_path.strip():
        raise PackageError(
            "INVALID_FOLDER_PATH",
            "folder_path must be a non-empty directory path.",
        )

    root = Path(folder_path).expanduser()
    if not root.exists() or not root.is_dir():
        raise PackageError(
            "INVALID_FOLDER_PATH",
            f"Folder does not exist or is not a directory: {folder_path}",
        )
    root = root.resolve()

    rules = _load_ignore_rules(root)
    rel_files, stripped_paths = _collect_files(root, rules)

    if len(rel_files) == 0:
        raise PackageError(
            "EMPTY_FOLDER",
            "No files remain after applying ignore rules.",
        )

    if len(rel_files) > MAX_FILE_COUNT:
        raise PackageError(
            "FILE_COUNT_EXCEEDED",
            f"File count {len(rel_files)} exceeds maximum of {MAX_FILE_COUNT}.",
            details={"files_count": len(rel_files), "max_files": MAX_FILE_COUNT},
        )

    oversized: list[str] = []
    for rel_posix in rel_files:
        try:
            size = (root / rel_posix).stat().st_size
        except OSError as exc:
            raise PackageError(
                "INVALID_FOLDER_PATH",
                f"Cannot stat file {rel_posix}: {exc}",
            ) from exc
        if size > MAX_FILE_BYTES:
            oversized.append(rel_posix)

    if oversized:
        raise PackageError(
            "SINGLE_FILE_TOO_LARGE",
            f"File(s) exceed {MAX_FILE_BYTES} bytes limit: {', '.join(oversized)}",
            details={"paths": oversized, "max_file_bytes": MAX_FILE_BYTES},
        )

    filtered_set = set(rel_files)
    missing_required = [req for req in REQUIRED_FILES if req not in filtered_set]
    if missing_required:
        raise PackageError(
            "MISSING_REQUIRED_FILE",
            f"Required file(s) missing: {', '.join(missing_required)}",
            details={"missing_files": missing_required},
        )

    _validate_manifest(root, filtered_set)

    archive_bytes = _build_deterministic_tar_gz(root, rel_files)
    compressed_size = len(archive_bytes)
    if compressed_size > MAX_ARCHIVE_BYTES:
        raise PackageError(
            "SIZE_LIMIT_EXCEEDED",
            f"Compressed archive size {compressed_size} bytes exceeds limit of {MAX_ARCHIVE_BYTES} bytes.",
            details={
                "compressed_size_bytes": compressed_size,
                "max_archive_bytes": MAX_ARCHIVE_BYTES,
            },
        )

    sha256 = hashlib.sha256(archive_bytes).hexdigest()
    return PackageResult(
        archive_bytes=archive_bytes,
        sha256=sha256,
        files_count=len(rel_files),
        compressed_size_bytes=compressed_size,
        stripped_paths=stripped_paths,
    )
