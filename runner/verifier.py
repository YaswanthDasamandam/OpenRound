"""Deterministic 4-gate assessment archive verifier for OpenRound."""

from __future__ import annotations

import json
import ntpath
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import uuid
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from typing import Any, TypedDict

MAX_ARCHIVE_BYTES = 50 * 1024 * 1024  # 50 MB
MAX_FILE_COUNT = 5000
MAX_SINGLE_FILE_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_LOGS_TAIL_CHARS = 4000

REQUIRED_ROOT_FILES = ("openround.json", "README.md", "evaluation.md")
REQUIRED_MANIFEST_KEYS = frozenset(
    {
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
    }
)
OPTIONAL_MANIFEST_KEYS = frozenset({"run_command", "reference_solution_dir"})
FORBIDDEN_DIR_NAMES = frozenset({".git"})
FORBIDDEN_ENV_FILENAMES = frozenset(
    {
        ".env",
        ".env.local",
        ".env.development",
        ".env.production",
        ".env.test",
    }
)
VALID_RUNNER_MODES = frozenset({"auto", "docker", "local"})
DOCKER_TAG_SAFE_RE = re.compile(r"[^a-z0-9._-]+")


class VerificationChecks(TypedDict, total=False):
    hygiene_gate_passed: bool
    manifest_gate_passed: bool
    docker_build_passed: bool
    setup_passed: bool
    test_execution_valid: bool
    docker_mode: str
    expected_starter_outcome: str | None
    actual_starter_outcome: str | None
    tests_summary: str | None
    reference_solution_checked: bool
    reference_solution_passed: bool | None
    reference_tests_summary: str | None
    locked_test_files: list[str]
    stripped_evaluator_files: list[str]
    candidate_bundle_uri: str | None


class VerificationResult(TypedDict):
    status: str
    title: str | None
    checks: VerificationChecks
    failed_gate: str | None
    error_code: str | None
    errors: list[str]
    logs_tail: str | None


def _default_storage_dir() -> Path:
    env_dir = os.environ.get("OPENROUND_STORAGE_DIR")
    if env_dir:
        return Path(env_dir)
    return Path(__file__).resolve().parent.parent / ".openround_s3"


def _resolve_archive_path(s3_archive_uri: str, storage_dir: Path) -> Path:
    storage_root = storage_dir.resolve()
    uri = s3_archive_uri.strip()

    if uri.startswith("local-s3://"):
        rel = uri[len("local-s3://") :].lstrip("/")
        candidate = (storage_root / rel).resolve()
        if not candidate.is_relative_to(storage_root):
            raise ValueError(f"Archive URI escapes storage root: {s3_archive_uri}")
        return candidate

    if uri.startswith("s3://"):
        without_scheme = uri[len("s3://") :]
        parts = without_scheme.split("/", 1)
        rel = parts[1] if len(parts) == 2 else ""
        rel = rel.lstrip("/")
        candidate = (storage_root / rel).resolve()
        if not candidate.is_relative_to(storage_root):
            raise ValueError(f"Archive URI escapes storage root: {s3_archive_uri}")
        return candidate

    raw_path = Path(uri)
    if raw_path.is_absolute():
        return raw_path.resolve()
    direct = raw_path.resolve()
    if direct.exists():
        return direct
    candidate = (storage_root / raw_path).resolve()
    if not candidate.is_relative_to(storage_root):
        raise ValueError(f"Archive path escapes storage root: {s3_archive_uri}")
    return candidate


def _tail_logs(*chunks: str | None) -> str | None:
    combined = "\n".join(c.strip() for c in chunks if c and c.strip())
    if not combined:
        return None
    if len(combined) <= MAX_LOGS_TAIL_CHARS:
        return combined
    return combined[-MAX_LOGS_TAIL_CHARS:]


def _make_failure(
    *,
    failed_gate: str,
    error_code: str,
    errors: list[str],
    checks: VerificationChecks,
    title: str | None = None,
    logs_tail: str | None = None,
) -> VerificationResult:
    return {
        "status": "failed",
        "title": title,
        "checks": checks,
        "failed_gate": failed_gate,
        "error_code": error_code,
        "errors": errors,
        "logs_tail": logs_tail,
    }


def _normalize_archive_relpath(raw_name: str, *, allow_root_dot: bool = False) -> list[str] | None:
    """Validate and split an archive member path into safe relative components."""
    if not raw_name or "\x00" in raw_name:
        raise ValueError("Archive entry contains empty or NUL path")

    if raw_name.startswith(("/", "\\")):
        raise ValueError(f"Absolute path not allowed in archive: {raw_name}")

    drive, _ = ntpath.splitdrive(raw_name)
    if drive:
        raise ValueError(f"Drive-qualified path not allowed in archive: {raw_name}")

    # Normalize separators for traversal checking on both POSIX and Windows.
    parts = [p for p in re.split(r"[\\/]+", raw_name) if p != ""]
    while parts and parts[0] == ".":
        parts.pop(0)

    if not parts:
        if allow_root_dot:
            return None
        raise ValueError(f"Invalid empty relative path in archive: {raw_name}")

    for part in parts:
        if part in (".", ".."):
            raise ValueError(f"Path traversal segment not allowed in archive: {raw_name}")

    return parts


def _check_forbidden_parts(parts: list[str], raw_name: str) -> None:
    for part in parts:
        if part in FORBIDDEN_DIR_NAMES:
            raise PermissionError(f"Forbidden directory '{part}' in archive: {raw_name}")
    if parts[-1] in FORBIDDEN_ENV_FILENAMES:
        raise PermissionError(f"Forbidden secret file '{parts[-1]}' in archive: {raw_name}")


def _extract_tar_gz(archive_path: Path, dest_dir: Path) -> tuple[int, str | None, str | None]:
    """Safely extract a .tar.gz archive into dest_dir; returns (file_count, error_code, error_msg)."""
    dest_root = dest_dir.resolve()
    file_count = 0

    try:
        with tarfile.open(archive_path, mode="r:gz") as tf:
            for member in tf:
                if member.issym() or member.islnk():
                    return file_count, "SYMLINK_NOT_ALLOWED", f"Symlinks/hardlinks are not allowed: {member.name}"
                if not (member.isfile() or member.isdir()):
                    return file_count, "SYMLINK_NOT_ALLOWED", f"Unsupported archive entry type: {member.name}"

                try:
                    parts = _normalize_archive_relpath(member.name, allow_root_dot=member.isdir())
                except ValueError as exc:
                    return file_count, "PATH_TRAVERSAL_DETECTED", str(exc)

                if parts is None:
                    continue

                try:
                    _check_forbidden_parts(parts, member.name)
                except PermissionError as exc:
                    return file_count, "FORBIDDEN_FILE_PRESENT", str(exc)

                target = (dest_root / Path(*parts)).resolve()
                if not target.is_relative_to(dest_root):
                    return file_count, "PATH_TRAVERSAL_DETECTED", f"Path escapes root: {member.name}"

                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                file_count += 1
                if file_count > MAX_FILE_COUNT:
                    return file_count, "FILE_COUNT_EXCEEDED", f"Archive exceeds max {MAX_FILE_COUNT} files"

                if member.size > MAX_SINGLE_FILE_BYTES:
                    return (
                        file_count,
                        "SINGLE_FILE_TOO_LARGE",
                        f"File '{member.name}' ({member.size} bytes) exceeds 5 MB limit",
                    )

                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    return file_count, "INVALID_ARCHIVE", f"Unable to read tar member: {member.name}"

                written = 0
                with src, open(target, "wb") as out:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > MAX_SINGLE_FILE_BYTES:
                            return (
                                file_count,
                                "SINGLE_FILE_TOO_LARGE",
                                f"File '{member.name}' exceeds 5 MB limit",
                            )
                        out.write(chunk)
    except (tarfile.TarError, EOFError, zlib.error, OSError) as exc:
        return file_count, "INVALID_ARCHIVE", f"Failed to read .tar.gz archive: {exc}"

    return file_count, None, None


def _extract_zip(archive_path: Path, dest_dir: Path) -> tuple[int, str | None, str | None]:
    """Safely extract a .zip archive into dest_dir; returns (file_count, error_code, error_msg)."""
    dest_root = dest_dir.resolve()
    file_count = 0

    try:
        with zipfile.ZipFile(archive_path, mode="r") as zf:
            for info in zf.infolist():
                mode = (info.external_attr >> 16) & 0xFFFF
                if mode and (
                    stat.S_ISLNK(mode)
                    or stat.S_ISFIFO(mode)
                    or stat.S_ISCHR(mode)
                    or stat.S_ISBLK(mode)
                    or stat.S_ISSOCK(mode)
                ):
                    return file_count, "SYMLINK_NOT_ALLOWED", f"Symlinks/special files are not allowed: {info.filename}"

                is_dir = info.is_dir()
                try:
                    parts = _normalize_archive_relpath(info.filename, allow_root_dot=is_dir)
                except ValueError as exc:
                    return file_count, "PATH_TRAVERSAL_DETECTED", str(exc)

                if parts is None:
                    continue

                try:
                    _check_forbidden_parts(parts, info.filename)
                except PermissionError as exc:
                    return file_count, "FORBIDDEN_FILE_PRESENT", str(exc)

                target = (dest_root / Path(*parts)).resolve()
                if not target.is_relative_to(dest_root):
                    return file_count, "PATH_TRAVERSAL_DETECTED", f"Path escapes root: {info.filename}"

                if is_dir:
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                file_count += 1
                if file_count > MAX_FILE_COUNT:
                    return file_count, "FILE_COUNT_EXCEEDED", f"Archive exceeds max {MAX_FILE_COUNT} files"

                if info.file_size > MAX_SINGLE_FILE_BYTES:
                    return (
                        file_count,
                        "SINGLE_FILE_TOO_LARGE",
                        f"File '{info.filename}' ({info.file_size} bytes) exceeds 5 MB limit",
                    )

                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with zf.open(info, "r") as src, open(target, "wb") as out:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > MAX_SINGLE_FILE_BYTES:
                            return (
                                file_count,
                                "SINGLE_FILE_TOO_LARGE",
                                f"File '{info.filename}' exceeds 5 MB limit",
                            )
                        out.write(chunk)
    except (zipfile.BadZipFile, EOFError, zlib.error, RuntimeError, OSError) as exc:
        return file_count, "INVALID_ARCHIVE", f"Failed to read .zip archive: {exc}"

    return file_count, None, None


def _run_hygiene_gate(archive_path: Path, clean_dir: Path) -> tuple[str | None, str | None]:
    """Gate 1: Verify archive existence, size cap, format, and safe extraction."""
    if not archive_path.is_file():
        return "ARCHIVE_NOT_FOUND", f"Archive does not exist: {archive_path}"

    archive_size = archive_path.stat().st_size
    if archive_size > MAX_ARCHIVE_BYTES:
        return "SIZE_LIMIT_EXCEEDED", f"Archive size {archive_size} exceeds 50 MB limit"

    lower_name = archive_path.name.lower()
    if lower_name.endswith(".tar.gz") or lower_name.endswith(".tgz"):
        file_count, err_code, err_msg = _extract_tar_gz(archive_path, clean_dir)
    elif lower_name.endswith(".zip"):
        file_count, err_code, err_msg = _extract_zip(archive_path, clean_dir)
    else:
        return "INVALID_ARCHIVE", f"Unsupported archive format (expected .tar.gz or .zip): {archive_path.name}"

    if err_code is not None:
        return err_code, err_msg

    if file_count == 0:
        return "EMPTY_ARCHIVE", "Archive contains no regular files"

    return None, None


def _validate_safe_rel_file(workspace: Path, raw_path: Any, field_name: str) -> tuple[Path | None, str | None]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, f"'{field_name}' entries must be non-empty relative path strings"

    try:
        parts = _normalize_archive_relpath(raw_path, allow_root_dot=False)
    except ValueError as exc:
        return None, f"Invalid path in '{field_name}': {exc}"

    assert parts is not None
    root = workspace.resolve()
    resolved = (root / Path(*parts)).resolve()
    if not resolved.is_relative_to(root):
        return None, f"Path in '{field_name}' escapes workspace root: {raw_path}"
    if resolved.is_symlink() or not resolved.is_file():
        return None, f"File declared in '{field_name}' does not exist as a regular file: {raw_path}"
    return resolved, None


def _validate_safe_rel_dir(workspace: Path, raw_path: Any, field_name: str) -> tuple[str | None, str | None]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, f"'{field_name}' must be a non-empty relative directory path string"

    try:
        parts = _normalize_archive_relpath(raw_path, allow_root_dot=False)
    except ValueError as exc:
        return None, f"Invalid path in '{field_name}': {exc}"

    assert parts is not None
    root = workspace.resolve()
    resolved = (root / Path(*parts)).resolve()
    if not resolved.is_relative_to(root) or resolved == root:
        return None, f"Directory in '{field_name}' must be a subdirectory inside workspace root: {raw_path}"
    if resolved.is_symlink() or not resolved.is_dir():
        return None, f"Directory declared in '{field_name}' does not exist: {raw_path}"

    has_regular_file = any(p.is_file() and not p.is_symlink() for p in resolved.rglob("*"))
    if not has_regular_file:
        return None, f"Directory declared in '{field_name}' contains no files: {raw_path}"

    return PurePosixPath(*parts).as_posix(), None


def _run_manifest_gate(clean_dir: Path) -> tuple[dict[str, Any] | None, str | None, list[str]]:
    """Gate 2: Validate required root files and openround.json schema."""
    missing = [
        name for name in REQUIRED_ROOT_FILES if not (clean_dir / name).is_file() or (clean_dir / name).is_symlink()
    ]
    if missing:
        return (
            None,
            "MISSING_REQUIRED_FILE",
            [f"Missing required root file(s): {', '.join(missing)}"],
        )

    manifest_path = clean_dir / "openround.json"
    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
        manifest = json.loads(raw_text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, "INVALID_MANIFEST", [f"openround.json is not valid UTF-8 JSON: {exc}"]

    if not isinstance(manifest, dict):
        return None, "INVALID_MANIFEST", ["openround.json must be a JSON object"]

    errors: list[str] = []
    keys = set(manifest.keys())
    missing_keys = sorted(REQUIRED_MANIFEST_KEYS - keys)
    if missing_keys:
        errors.append(f"Missing required manifest field(s): {', '.join(missing_keys)}")

    extra_keys = sorted(keys - REQUIRED_MANIFEST_KEYS - OPTIONAL_MANIFEST_KEYS)
    if extra_keys:
        errors.append(f"Unknown extra manifest field(s) not allowed: {', '.join(extra_keys)}")

    title = manifest.get("title")
    if "title" in manifest:
        if not isinstance(title, str) or len(title.strip()) < 5 or len(title) > 120:
            errors.append("'title' must be a string with length 5..120")

    difficulty = manifest.get("difficulty")
    if "difficulty" in manifest and difficulty not in ("easy", "medium", "hard"):
        errors.append("'difficulty' must be one of: easy, medium, hard")

    time_limit = manifest.get("time_limit_minutes")
    if "time_limit_minutes" in manifest:
        if isinstance(time_limit, bool) or not isinstance(time_limit, int) or not (15 <= time_limit <= 240):
            errors.append("'time_limit_minutes' must be an integer between 15 and 240")

    tags = manifest.get("tags")
    if "tags" in manifest:
        if not isinstance(tags, list) or not (1 <= len(tags) <= 12):
            errors.append("'tags' must be a list of 1..12 strings")
        elif any(not isinstance(t, str) or not t.strip() or len(t) > 40 for t in tags):
            errors.append("Every item in 'tags' must be a non-empty string (<= 40 chars)")

    docker_cfg = manifest.get("docker")
    if "docker" in manifest:
        if not isinstance(docker_cfg, dict):
            errors.append("'docker' must be an object with either 'image' or 'dockerfile'")
        else:
            docker_keys = set(docker_cfg.keys())
            unknown_docker = sorted(docker_keys - {"image", "dockerfile"})
            if unknown_docker:
                errors.append(f"Unknown extra 'docker' field(s): {', '.join(unknown_docker)}")
            has_image = "image" in docker_cfg
            has_dockerfile = "dockerfile" in docker_cfg
            if has_image == has_dockerfile:
                errors.append("'docker' must specify exactly one of 'image' or 'dockerfile'")
            elif has_image:
                img = docker_cfg["image"]
                if not isinstance(img, str) or not img.strip():
                    errors.append("'docker.image' must be a non-empty string")
            else:
                _, df_err = _validate_safe_rel_file(clean_dir, docker_cfg["dockerfile"], "docker.dockerfile")
                if df_err:
                    errors.append(df_err)

    for cmd_field in ("setup_command", "test_command"):
        if cmd_field in manifest:
            cmd_val = manifest[cmd_field]
            if not isinstance(cmd_val, str) or not cmd_val.strip() or len(cmd_val) > 500:
                errors.append(f"'{cmd_field}' must be a non-empty string (<= 500 chars)")

    if "run_command" in manifest:
        run_cmd = manifest["run_command"]
        if not isinstance(run_cmd, str) or len(run_cmd) > 500:
            errors.append("'run_command' must be a string (<= 500 chars)")

    locked = manifest.get("locked_test_files")
    if "locked_test_files" in manifest:
        if not isinstance(locked, list) or len(locked) < 1:
            errors.append("'locked_test_files' must be a non-empty list of relative file paths")
        else:
            for item in locked:
                _, lf_err = _validate_safe_rel_file(clean_dir, item, "locked_test_files")
                if lf_err:
                    errors.append(lf_err)

    expected_outcome = manifest.get("expected_starter_outcome")
    if "expected_starter_outcome" in manifest and expected_outcome not in ("fail", "pass"):
        errors.append("'expected_starter_outcome' must be 'fail' or 'pass'")

    timeout_sec = manifest.get("timeout_sec")
    if "timeout_sec" in manifest:
        if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, int) or not (10 <= timeout_sec <= 300):
            errors.append("'timeout_sec' must be an integer between 10 and 300")

    if "reference_solution_dir" in manifest:
        norm_ref_dir, ref_err = _validate_safe_rel_dir(clean_dir, manifest["reference_solution_dir"], "reference_solution_dir")
        if ref_err:
            errors.append(ref_err)
        elif norm_ref_dir is not None and isinstance(locked, list):
            locked_norm = {
                PurePosixPath(Path(str(x)).as_posix()).as_posix()
                for x in locked
                if isinstance(x, str)
            }
            ref_root = clean_dir / norm_ref_dir
            for item in ref_root.rglob("*"):
                if item.is_file():
                    rel_overlay = item.relative_to(ref_root).as_posix()
                    if rel_overlay in locked_norm:
                        errors.append(
                            f"'reference_solution_dir' must not overwrite locked test file: {rel_overlay}"
                        )
            manifest["reference_solution_dir"] = norm_ref_dir

    if errors:
        return manifest, "INVALID_MANIFEST", errors

    return manifest, None, []


def _is_docker_available() -> bool:
    try:
        proc = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def _make_tree_writable(root: Path) -> None:
    """Restore write permissions across root so Windows TemporaryDirectory cleanup succeeds."""
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dp = Path(dirpath)
        try:
            os.chmod(dp, 0o755)
        except OSError:
            pass
        for name in filenames:
            fp = dp / name
            try:
                os.chmod(fp, 0o644)
            except OSError:
                pass
        for name in dirnames:
            sub = dp / name
            try:
                os.chmod(sub, 0o755)
            except OSError:
                pass


def _is_command_not_found(exit_code: int, output: str) -> bool:
    if exit_code in (127, 9009):
        return True
    if exit_code != 0:
        lower = output.lower()
        if (
            "is not recognized as an internal or external command" in lower
            or "command not found" in lower
        ):
            return True
    return False


def _extract_tests_summary(output: str, exit_code: int) -> str:
    """Best-effort extraction of pytest/unittest summary line."""
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        # Match pytest summary lines like "=== 1 passed, 4 failed in 1.18s ==="
        if re.search(r"\b(passed|failed|error|errors|skipped)\b", stripped) and (
            "===" in stripped or re.search(r"\bin\s+\d+(\.\d+)?s\b", stripped)
        ):
            return stripped.strip("= ").strip()
        if stripped.startswith("Ran ") and " test" in stripped:
            return stripped
    return f"exited with code {exit_code}"


def _create_candidate_bundle(
    clean_dir: Path,
    output_path: Path,
    reference_solution_dir: str | None = None,
) -> list[str]:
    """Create candidate_bundle.tar.gz from clean_dir stripping evaluation.md and reference_solution_dir."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_bundle = output_path.parent / f".tmp-{uuid.uuid4().hex[:8]}-{output_path.name}"
    stripped: list[str] = []
    clean_root = clean_dir.resolve()
    ref_norm = reference_solution_dir.strip("/") if reference_solution_dir else None

    try:
        with tarfile.open(tmp_bundle, mode="w:gz") as tf:
            for item in sorted(clean_root.rglob("*")):
                rel_posix = PurePosixPath(item.relative_to(clean_root).as_posix()).as_posix()
                if rel_posix == "evaluation.md":
                    if "evaluation.md" not in stripped:
                        stripped.append("evaluation.md")
                    continue
                if ref_norm and (rel_posix == ref_norm or rel_posix.startswith(f"{ref_norm}/")):
                    marker = f"{ref_norm}/"
                    if marker not in stripped:
                        stripped.append(marker)
                    continue
                tf.add(item, arcname=rel_posix, recursive=False)
        os.replace(tmp_bundle, output_path)
    finally:
        if tmp_bundle.exists():
            try:
                tmp_bundle.unlink()
            except OSError:
                pass

    return stripped


def _apply_reference_solution_overlay(workspace: Path, ref_dir_rel: str) -> None:
    """Copy files from ref_dir_rel onto workspace root and remove ref_dir_rel."""
    ref_root = (workspace / ref_dir_rel).resolve()
    ws_root = workspace.resolve()
    for item in sorted(ref_root.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(ref_root)
        dest = (ws_root / rel).resolve()
        if not dest.is_relative_to(ws_root):
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, dest)
    shutil.rmtree(ref_root)


def _docker_safe_tag(assessment_id: str | None, revision: int | None) -> str:
    raw = f"{(assessment_id or 'local').lower()}-{revision if revision is not None else 0}-{uuid.uuid4().hex[:8]}"
    cleaned = DOCKER_TAG_SAFE_RE.sub("-", raw).strip(".-")
    return f"openround-verify:{cleaned or 'local'}"


def _execute_in_docker(
    *,
    exec_dir: Path,
    manifest: dict[str, Any],
    assessment_id: str | None,
    revision: int | None,
    checks: VerificationChecks,
    title: str,
) -> tuple[VerificationResult | None, int | None, str]:
    """Run setup and tests inside Docker. Returns (failure_result, test_exit_code, test_output)."""
    docker_cfg = manifest["docker"]
    timeout_sec = manifest["timeout_sec"]
    setup_command = manifest["setup_command"]
    test_command = manifest["test_command"]
    locked_files: list[str] = manifest["locked_test_files"]
    skip_setup = os.environ.get("OPENROUND_SKIP_SETUP") == "1"

    built_tag: str | None = None
    image_ref: str
    container_name = f"openround-verify-{uuid.uuid4().hex[:12]}"

    try:
        if "dockerfile" in docker_cfg:
            built_tag = _docker_safe_tag(assessment_id, revision)
            dockerfile_rel = PurePosixPath(Path(docker_cfg["dockerfile"]).as_posix()).as_posix()
            try:
                build_proc = subprocess.run(
                    ["docker", "build", "-t", built_tag, "-f", dockerfile_rel, "."],
                    cwd=exec_dir,
                    capture_output=True,
                    text=True,
                    timeout=max(timeout_sec, 180),
                )
            except subprocess.TimeoutExpired as exc:
                return (
                    _make_failure(
                        failed_gate="SETUP_OR_DOCKER_GATE",
                        error_code="DOCKER_BUILD_TIMEOUT",
                        errors=[f"docker build timed out after {max(timeout_sec, 180)}s"],
                        checks=checks,
                        title=title,
                        logs_tail=_tail_logs(
                            exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout,
                            exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr,
                        ),
                    ),
                    None,
                    "",
                )
            if build_proc.returncode != 0:
                return (
                    _make_failure(
                        failed_gate="SETUP_OR_DOCKER_GATE",
                        error_code="DOCKER_BUILD_FAILED",
                        errors=[f"docker build exited with code {build_proc.returncode}"],
                        checks=checks,
                        title=title,
                        logs_tail=_tail_logs(build_proc.stdout, build_proc.stderr),
                    ),
                    None,
                    "",
                )
            image_ref = built_tag
        else:
            image_ref = docker_cfg["image"]
            inspect_proc = subprocess.run(
                ["docker", "image", "inspect", image_ref],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if inspect_proc.returncode != 0:
                try:
                    pull_proc = subprocess.run(
                        ["docker", "pull", image_ref],
                        capture_output=True,
                        text=True,
                        timeout=max(timeout_sec, 180),
                    )
                except subprocess.TimeoutExpired as exc:
                    return (
                        _make_failure(
                            failed_gate="SETUP_OR_DOCKER_GATE",
                            error_code="DOCKER_PULL_TIMEOUT",
                            errors=[f"docker pull '{image_ref}' timed out"],
                            checks=checks,
                            title=title,
                            logs_tail=_tail_logs(
                                exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout,
                                exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr,
                            ),
                        ),
                        None,
                        "",
                    )
                if pull_proc.returncode != 0:
                    return (
                        _make_failure(
                            failed_gate="SETUP_OR_DOCKER_GATE",
                            error_code="DOCKER_PULL_FAILED",
                            errors=[f"docker pull '{image_ref}' failed with code {pull_proc.returncode}"],
                            checks=checks,
                            title=title,
                            logs_tail=_tail_logs(pull_proc.stdout, pull_proc.stderr),
                        ),
                        None,
                        "",
                    )

        checks["docker_build_passed"] = True

        sleep_sec = timeout_sec * 2 + 60
        start_proc = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--name",
                container_name,
                "--network=bridge",
                "-v",
                f"{exec_dir.resolve()}:/workspace",
                "-w",
                "/workspace",
                image_ref,
                "sh",
                "-c",
                f"sleep {sleep_sec}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if start_proc.returncode != 0:
            return (
                _make_failure(
                    failed_gate="SETUP_OR_DOCKER_GATE",
                    error_code="DOCKER_RUN_FAILED",
                    errors=[f"Failed to start verification container (exit {start_proc.returncode})"],
                    checks=checks,
                    title=title,
                    logs_tail=_tail_logs(start_proc.stdout, start_proc.stderr),
                ),
                None,
                "",
            )

        if not skip_setup:
            try:
                setup_proc = subprocess.run(
                    ["docker", "exec", container_name, "sh", "-c", setup_command],
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                )
            except subprocess.TimeoutExpired as exc:
                return (
                    _make_failure(
                        failed_gate="SETUP_OR_DOCKER_GATE",
                        error_code="SETUP_TIMEOUT",
                        errors=[f"setup_command timed out after {timeout_sec}s"],
                        checks=checks,
                        title=title,
                        logs_tail=_tail_logs(
                            exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout,
                            exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr,
                        ),
                    ),
                    None,
                    "",
                )
            if setup_proc.returncode != 0:
                return (
                    _make_failure(
                        failed_gate="SETUP_OR_DOCKER_GATE",
                        error_code="SETUP_FAILED",
                        errors=[f"setup_command exited with code {setup_proc.returncode}"],
                        checks=checks,
                        title=title,
                        logs_tail=_tail_logs(setup_proc.stdout, setup_proc.stderr),
                    ),
                    None,
                    "",
                )

        checks["setup_passed"] = True

        # Lock test files read-only before running test_command
        posix_locked = [PurePosixPath(Path(p).as_posix()).as_posix() for p in locked_files]
        subprocess.run(
            ["docker", "exec", container_name, "chmod", "444", *posix_locked],
            capture_output=True,
            text=True,
            timeout=10,
        )
        for rel_file in locked_files:
            os.chmod(exec_dir / rel_file, 0o444)

        try:
            test_proc = subprocess.run(
                ["docker", "exec", container_name, "sh", "-c", test_command],
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
        except subprocess.TimeoutExpired as exc:
            return (
                _make_failure(
                    failed_gate="TEST_GATE",
                    error_code="TEST_TIMEOUT",
                    errors=[f"test_command timed out after {timeout_sec}s"],
                    checks=checks,
                    title=title,
                    logs_tail=_tail_logs(
                        exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout,
                        exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr,
                    ),
                ),
                None,
                "",
            )

        combined_output = "\n".join(part for part in (test_proc.stdout, test_proc.stderr) if part)
        return None, test_proc.returncode, combined_output
    finally:
        subprocess.run(["docker", "rm", "-f", container_name], capture_output=True, timeout=15)
        if built_tag:
            subprocess.run(["docker", "rmi", "-f", built_tag], capture_output=True, timeout=15)
        _make_tree_writable(exec_dir)


def _execute_local(
    *,
    exec_dir: Path,
    manifest: dict[str, Any],
    checks: VerificationChecks,
    title: str,
) -> tuple[VerificationResult | None, int | None, str]:
    """Run setup and tests in isolated local temp copy when Docker is unavailable or local mode is active."""
    timeout_sec = manifest["timeout_sec"]
    setup_command = manifest["setup_command"]
    test_command = manifest["test_command"]
    locked_files: list[str] = manifest["locked_test_files"]
    skip_setup = os.environ.get("OPENROUND_SKIP_SETUP") == "1"

    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")

    # Local fallback skips docker build/pull; mark docker_build_passed true to indicate env step readiness.
    checks["docker_build_passed"] = True

    try:
        if not skip_setup:
            try:
                setup_proc = subprocess.run(
                    setup_command,
                    cwd=exec_dir,
                    shell=True,
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    env=env,
                )
            except subprocess.TimeoutExpired as exc:
                return (
                    _make_failure(
                        failed_gate="SETUP_OR_DOCKER_GATE",
                        error_code="SETUP_TIMEOUT",
                        errors=[f"setup_command timed out after {timeout_sec}s"],
                        checks=checks,
                        title=title,
                        logs_tail=_tail_logs(
                            exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout,
                            exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr,
                        ),
                    ),
                    None,
                    "",
                )
            if setup_proc.returncode != 0:
                return (
                    _make_failure(
                        failed_gate="SETUP_OR_DOCKER_GATE",
                        error_code="SETUP_FAILED",
                        errors=[f"setup_command exited with code {setup_proc.returncode}"],
                        checks=checks,
                        title=title,
                        logs_tail=_tail_logs(setup_proc.stdout, setup_proc.stderr),
                    ),
                    None,
                    "",
                )

        checks["setup_passed"] = True

        for rel_file in locked_files:
            os.chmod(exec_dir / rel_file, 0o444)

        try:
            test_proc = subprocess.run(
                test_command,
                cwd=exec_dir,
                shell=True,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            return (
                _make_failure(
                    failed_gate="TEST_GATE",
                    error_code="TEST_TIMEOUT",
                    errors=[f"test_command timed out after {timeout_sec}s"],
                    checks=checks,
                    title=title,
                    logs_tail=_tail_logs(
                        exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout,
                        exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr,
                    ),
                ),
                None,
                "",
            )

        combined_output = "\n".join(part for part in (test_proc.stdout, test_proc.stderr) if part)
        return None, test_proc.returncode, combined_output
    finally:
        _make_tree_writable(exec_dir)


def verify_archive(
    s3_archive_uri: str,
    storage_dir: str | Path | None = None,
    assessment_id: str | None = None,
    revision: int | None = None,
    runner_mode: str | None = None,
) -> VerificationResult:
    """Pull an assessment archive from storage and execute all 4 verification gates."""
    resolved_storage = Path(storage_dir) if storage_dir is not None else _default_storage_dir()

    checks: VerificationChecks = {
        "hygiene_gate_passed": False,
        "manifest_gate_passed": False,
        "docker_build_passed": False,
        "setup_passed": False,
        "test_execution_valid": False,
        "expected_starter_outcome": None,
        "actual_starter_outcome": None,
        "tests_summary": None,
        "reference_solution_checked": False,
        "reference_solution_passed": None,
        "reference_tests_summary": None,
        "locked_test_files": [],
        "stripped_evaluator_files": [],
    }

    try:
        archive_path = _resolve_archive_path(s3_archive_uri, resolved_storage)
    except ValueError as exc:
        return _make_failure(
            failed_gate="HYGIENE_GATE",
            error_code="PATH_TRAVERSAL_DETECTED",
            errors=[str(exc)],
            checks=checks,
        )

    with tempfile.TemporaryDirectory(prefix="openround-runner-") as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        clean_dir = tmp_root / "clean"
        exec_dir = tmp_root / "exec"
        clean_dir.mkdir(parents=True, exist_ok=True)

        # Gate 1: Archive & Hygiene
        err_code, err_msg = _run_hygiene_gate(archive_path, clean_dir)
        if err_code is not None:
            return _make_failure(
                failed_gate="HYGIENE_GATE",
                error_code=err_code,
                errors=[err_msg or "Hygiene gate failed"],
                checks=checks,
            )
        checks["hygiene_gate_passed"] = True

        # Gate 2: Structure & Manifest
        manifest, err_code, manifest_errors = _run_manifest_gate(clean_dir)
        parsed_title = (
            manifest.get("title")
            if isinstance(manifest, dict) and isinstance(manifest.get("title"), str)
            else None
        )
        if err_code is not None or manifest is None:
            return _make_failure(
                failed_gate="MANIFEST_GATE",
                error_code=err_code or "INVALID_MANIFEST",
                errors=manifest_errors,
                checks=checks,
                title=parsed_title,
            )

        title: str = manifest["title"]
        expected_outcome: str = manifest["expected_starter_outcome"]
        locked_files: list[str] = list(manifest["locked_test_files"])

        checks["manifest_gate_passed"] = True
        checks["expected_starter_outcome"] = expected_outcome
        checks["locked_test_files"] = locked_files

        # Gate 3 & 4: Docker / Sandbox Execution
        mode = (runner_mode or os.environ.get("OPENROUND_RUNNER_MODE") or "auto").strip().lower()
        if mode not in VALID_RUNNER_MODES:
            return _make_failure(
                failed_gate="SETUP_OR_DOCKER_GATE",
                error_code="INVALID_RUNNER_MODE",
                errors=[f"Unsupported OPENROUND_RUNNER_MODE '{mode}'; expected auto, docker, or local"],
                checks=checks,
                title=title,
            )

        if mode == "local":
            docker_mode = "local_fallback"
        else:
            docker_ok = _is_docker_available()
            if docker_ok:
                docker_mode = "docker"
            elif mode == "docker":
                return _make_failure(
                    failed_gate="SETUP_OR_DOCKER_GATE",
                    error_code="DOCKER_UNAVAILABLE",
                    errors=["Docker daemon is not reachable and OPENROUND_RUNNER_MODE=docker"],
                    checks=checks,
                    title=title,
                )
            else:
                docker_mode = "local_fallback"

        checks["docker_mode"] = docker_mode

        # Copy clean workspace so test artifacts/chmod don't taint candidate_bundle.tar.gz.
        shutil.copytree(clean_dir, exec_dir)
        if manifest.get("reference_solution_dir"):
            starter_ref_dir = exec_dir / manifest["reference_solution_dir"]
            if starter_ref_dir.exists():
                shutil.rmtree(starter_ref_dir)

        try:
            if docker_mode == "docker":
                failure_res, exit_code, test_output = _execute_in_docker(
                    exec_dir=exec_dir,
                    manifest=manifest,
                    assessment_id=assessment_id,
                    revision=revision,
                    checks=checks,
                    title=title,
                )
            else:
                failure_res, exit_code, test_output = _execute_local(
                    exec_dir=exec_dir,
                    manifest=manifest,
                    checks=checks,
                    title=title,
                )
        finally:
            _make_tree_writable(exec_dir)

        if failure_res is not None:
            return failure_res

        assert exit_code is not None
        logs_tail = _tail_logs(test_output)

        if _is_command_not_found(exit_code, test_output):
            return _make_failure(
                failed_gate="TEST_GATE",
                error_code="TEST_RUNNER_NOT_FOUND",
                errors=[f"test_command runner executable not found (exit code {exit_code})"],
                checks=checks,
                title=title,
                logs_tail=logs_tail,
            )

        actual_outcome = "pass" if exit_code == 0 else "fail"
        checks["actual_starter_outcome"] = actual_outcome
        checks["tests_summary"] = _extract_tests_summary(test_output, exit_code)

        if actual_outcome != expected_outcome:
            if expected_outcome == "fail":
                return _make_failure(
                    failed_gate="TEST_GATE",
                    error_code="UNEXPECTED_STARTER_PASS",
                    errors=["Expected starter outcome 'fail', but test_command exited with code 0"],
                    checks=checks,
                    title=title,
                    logs_tail=logs_tail,
                )
            return _make_failure(
                failed_gate="TEST_GATE",
                error_code="STARTER_TESTS_FAILED",
                errors=[f"Expected starter outcome 'pass', but test_command exited with code {exit_code}"],
                checks=checks,
                title=title,
                logs_tail=logs_tail,
            )

        checks["test_execution_valid"] = True

        # Package candidate_bundle.tar.gz next to archive.tar.gz stripping evaluation.md and reference_solution_dir.
        ref_dir_rel: str | None = manifest.get("reference_solution_dir")
        bundle_path = archive_path.parent / "candidate_bundle.tar.gz"
        stripped_files = _create_candidate_bundle(clean_dir, bundle_path, reference_solution_dir=ref_dir_rel)
        checks["stripped_evaluator_files"] = stripped_files

        # Optional reference solution solvability proof (must pass 100% with locked tests intact).
        if ref_dir_rel:
            ref_exec_dir = tmp_root / "ref_exec"
            shutil.copytree(clean_dir, ref_exec_dir)
            _apply_reference_solution_overlay(ref_exec_dir, ref_dir_rel)
            ref_checks: VerificationChecks = dict(checks)
            try:
                if docker_mode == "docker":
                    ref_failure, ref_exit_code, ref_output = _execute_in_docker(
                        exec_dir=ref_exec_dir,
                        manifest=manifest,
                        assessment_id=assessment_id,
                        revision=revision,
                        checks=ref_checks,
                        title=title,
                    )
                else:
                    ref_failure, ref_exit_code, ref_output = _execute_local(
                        exec_dir=ref_exec_dir,
                        manifest=manifest,
                        checks=ref_checks,
                        title=title,
                    )
            finally:
                _make_tree_writable(ref_exec_dir)

            checks["reference_solution_checked"] = True
            if ref_failure is not None:
                checks["reference_solution_passed"] = False
                ref_failure["checks"] = checks
                return ref_failure

            assert ref_exit_code is not None
            ref_logs_tail = _tail_logs(ref_output)
            checks["reference_tests_summary"] = _extract_tests_summary(ref_output, ref_exit_code)
            if _is_command_not_found(ref_exit_code, ref_output):
                checks["reference_solution_passed"] = False
                return _make_failure(
                    failed_gate="TEST_GATE",
                    error_code="TEST_RUNNER_NOT_FOUND",
                    errors=[f"test_command runner executable not found for reference solution (exit {ref_exit_code})"],
                    checks=checks,
                    title=title,
                    logs_tail=ref_logs_tail,
                )
            if ref_exit_code != 0:
                checks["reference_solution_passed"] = False
                return _make_failure(
                    failed_gate="TEST_GATE",
                    error_code="REFERENCE_SOLUTION_FAILED",
                    errors=[f"Reference solution failed test_command with exit code {ref_exit_code}"],
                    checks=checks,
                    title=title,
                    logs_tail=ref_logs_tail,
                )
            checks["reference_solution_passed"] = True

        storage_root = resolved_storage.resolve()
        resolved_bundle = bundle_path.resolve()
        if resolved_bundle.is_relative_to(storage_root):
            rel_bundle = resolved_bundle.relative_to(storage_root).as_posix()
            checks["candidate_bundle_uri"] = f"local-s3://{rel_bundle}"

        return {
            "status": "verified",
            "title": title,
            "checks": checks,
            "failed_gate": None,
            "error_code": None,
            "errors": [],
            "logs_tail": logs_tail,
        }
