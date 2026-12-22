"""Deterministic 4-gate assessment archive verifier for OpenRound."""

from __future__ import annotations

import json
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
from typing import Any, Callable, Iterator, Protocol, TypedDict

from openround_core.contracts import (
    LIMITS,
    REQUIRED_FILES,
    check_forbidden_archive_parts,
    normalize_rel_parts,
    validate_manifest_dict,
)
from openround_core.store import get_storage_dir, resolve_s3_uri

MAX_ARCHIVE_BYTES = LIMITS["max_compressed_size_bytes"]
MAX_UNCOMPRESSED_BYTES = LIMITS["max_uncompressed_size_bytes"]
MAX_FILE_COUNT = LIMITS["max_files"]
MAX_SINGLE_FILE_BYTES = LIMITS["max_single_file_bytes"]
MAX_LOGS_TAIL_CHARS = 4000

REQUIRED_ROOT_FILES = tuple(REQUIRED_FILES)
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


def _tail_logs(*chunks: str | None) -> str | None:
    combined = "\n".join(c.strip() for c in chunks if c and c.strip())
    if not combined:
        return None
    return combined if len(combined) <= MAX_LOGS_TAIL_CHARS else combined[-MAX_LOGS_TAIL_CHARS:]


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


def _resolve_archive_path(s3_archive_uri: str, storage_dir: Path) -> Path:
    uri = s3_archive_uri.strip()
    if uri.startswith(("local-s3://", "s3://")):
        return resolve_s3_uri(uri, storage_dir=storage_dir)
    raw = Path(uri)
    if raw.is_absolute() or raw.exists():
        return raw.resolve()
    storage_root = storage_dir.resolve()
    candidate = (storage_root / raw).resolve()
    if not candidate.is_relative_to(storage_root):
        raise ValueError(f"Archive path escapes storage root: {s3_archive_uri}")
    return candidate


def _iter_archive_entries(archive_path: Path) -> Iterator[tuple[str, bool, bool, int, Any]]:
    """Yield (raw_name, is_dir, is_bad_type, declared_size, stream_opener) for .tar.gz or .zip."""
    lower = archive_path.name.lower()
    if lower.endswith((".tar.gz", ".tgz")):
        with tarfile.open(archive_path, mode="r:gz") as tf:
            for m in tf:
                bad = m.issym() or m.islnk() or not (m.isfile() or m.isdir())
                yield m.name, m.isdir(), bad, m.size, (lambda member=m: tf.extractfile(member))
    elif lower.endswith(".zip"):
        with zipfile.ZipFile(archive_path, mode="r") as zf:
            for info in zf.infolist():
                mode = (info.external_attr >> 16) & 0xFFFF
                bad = bool(
                    mode
                    and (
                        stat.S_ISLNK(mode)
                        or stat.S_ISFIFO(mode)
                        or stat.S_ISCHR(mode)
                        or stat.S_ISBLK(mode)
                        or stat.S_ISSOCK(mode)
                    )
                )
                yield info.filename, info.is_dir(), bad, info.file_size, (lambda i=info: zf.open(i, "r"))
    else:
        raise ValueError(f"Unsupported archive format (expected .tar.gz or .zip): {archive_path.name}")


def _run_hygiene_gate(archive_path: Path, clean_dir: Path) -> tuple[str | None, str | None]:
    """Gate 1: Unified safe extraction & hygiene checks for .tar.gz and .zip archives."""
    if not archive_path.is_file():
        return "ARCHIVE_NOT_FOUND", f"Archive does not exist: {archive_path}"

    archive_size = archive_path.stat().st_size
    if archive_size > MAX_ARCHIVE_BYTES:
        return "SIZE_LIMIT_EXCEEDED", f"Archive size {archive_size} exceeds 50 MB limit"

    dest_root = clean_dir.resolve()
    file_count = 0
    total_uncompressed = 0

    try:
        for raw_name, is_dir, is_bad_type, declared_size, open_stream in _iter_archive_entries(archive_path):
            if is_bad_type:
                return "SYMLINK_NOT_ALLOWED", f"Symlinks/special files are not allowed: {raw_name}"

            try:
                parts = normalize_rel_parts(raw_name, allow_root_dot=is_dir)
            except ValueError as exc:
                return "PATH_TRAVERSAL_DETECTED", str(exc)

            if parts is None:
                continue

            try:
                check_forbidden_archive_parts(parts, raw_name, is_dir=is_dir)
            except PermissionError as exc:
                return "FORBIDDEN_FILE_PRESENT", str(exc)

            target = (dest_root / Path(*parts)).resolve()
            if not target.is_relative_to(dest_root):
                return "PATH_TRAVERSAL_DETECTED", f"Path escapes root: {raw_name}"

            if is_dir:
                target.mkdir(parents=True, exist_ok=True)
                continue

            file_count += 1
            if file_count > MAX_FILE_COUNT:
                return "FILE_COUNT_EXCEEDED", f"Archive exceeds max {MAX_FILE_COUNT} files"
            if declared_size > MAX_SINGLE_FILE_BYTES:
                return "SINGLE_FILE_TOO_LARGE", f"File '{raw_name}' ({declared_size} bytes) exceeds 5 MB limit"

            target.parent.mkdir(parents=True, exist_ok=True)
            src = open_stream()
            if src is None:
                return "INVALID_ARCHIVE", f"Unable to read archive member: {raw_name}"

            written = 0
            with src, open(target, "wb") as out:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    written += len(chunk)
                    total_uncompressed += len(chunk)
                    if written > MAX_SINGLE_FILE_BYTES:
                        return "SINGLE_FILE_TOO_LARGE", f"File '{raw_name}' exceeds 5 MB limit"
                    if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
                        return "SIZE_LIMIT_EXCEEDED", f"Uncompressed archive exceeds {MAX_UNCOMPRESSED_BYTES} byte limit"
                    out.write(chunk)
    except ValueError as exc:
        return "INVALID_ARCHIVE", str(exc)
    except (tarfile.TarError, zipfile.BadZipFile, EOFError, zlib.error, RuntimeError, OSError) as exc:
        return "INVALID_ARCHIVE", f"Failed to read archive: {exc}"

    if file_count == 0:
        return "EMPTY_ARCHIVE", "Archive contains no regular files"

    return None, None


def _run_manifest_gate(clean_dir: Path) -> tuple[dict[str, Any] | None, str | None, list[str]]:
    """Gate 2: Validate required root files and openround.json via openround_core.contracts."""
    missing = [
        name for name in REQUIRED_ROOT_FILES if not (clean_dir / name).is_file() or (clean_dir / name).is_symlink()
    ]
    if missing:
        return None, "MISSING_REQUIRED_FILE", [f"Missing required root file(s): {', '.join(missing)}"]

    manifest_path = clean_dir / "openround.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, "INVALID_MANIFEST", [f"openround.json is not valid UTF-8 JSON: {exc}"]

    root = clean_dir.resolve()

    def _file_exists(rel_posix: str) -> bool:
        target = (root / rel_posix).resolve()
        return target.is_relative_to(root) and not target.is_symlink() and target.is_file()

    def _dir_has_files(rel_posix: str) -> tuple[bool, list[str]]:
        target = (root / rel_posix).resolve()
        if not target.is_relative_to(root) or target == root or target.is_symlink() or not target.is_dir():
            return False, []
        files = [
            p.relative_to(target).as_posix()
            for p in target.rglob("*")
            if p.is_file() and not p.is_symlink()
        ]
        return len(files) > 0, files

    return validate_manifest_dict(manifest, file_exists=_file_exists, dir_has_files=_dir_has_files)


def _is_docker_available() -> bool:
    try:
        proc = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=5)
        return proc.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def _make_tree_writable(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dp = Path(dirpath)
        for p, mode in [(dp, 0o755)] + [(dp / f, 0o644) for f in filenames] + [(dp / d, 0o755) for d in dirnames]:
            try:
                os.chmod(p, mode)
            except OSError:
                pass


def _is_command_not_found(exit_code: int, output: str) -> bool:
    if exit_code in (127, 9009):
        return True
    if exit_code != 0:
        lower = output.lower()
        return "is not recognized as an internal or external command" in lower or "command not found" in lower
    return False


def _is_harness_error(exit_code: int, output: str) -> bool:
    if exit_code == 126:
        return True
    if exit_code != 0:
        lower = output.lower()
        return (
            "no module named" in lower
            or "syntaxerror:" in lower
            or "indentationerror:" in lower
            or "error collecting" in lower
        )
    return False


def _extract_tests_summary(output: str, exit_code: int) -> str:
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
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

    def _normalize_tarinfo(ti: tarfile.TarInfo) -> tarfile.TarInfo:
        ti.mtime = 0
        ti.uid = 0
        ti.gid = 0
        ti.uname = ""
        ti.gname = ""
        return ti

    try:
        with tarfile.open(tmp_bundle, mode="w:gz", format=tarfile.PAX_FORMAT) as tf:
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
                tf.add(item, arcname=rel_posix, recursive=False, filter=_normalize_tarinfo)
        os.replace(tmp_bundle, output_path)
    finally:
        if tmp_bundle.exists():
            try:
                tmp_bundle.unlink()
            except OSError:
                pass

    return stripped


def _apply_reference_solution_overlay(workspace: Path, ref_dir_rel: str) -> None:
    ref_root = (workspace / ref_dir_rel).resolve()
    ws_root = workspace.resolve()
    for item in sorted(ref_root.rglob("*")):
        if not item.is_file():
            continue
        dest = (ws_root / item.relative_to(ref_root)).resolve()
        if dest.is_relative_to(ws_root):
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, dest)
    shutil.rmtree(ref_root)


class _SandboxBackend(Protocol):
    def prepare(self, exec_dir: Path, manifest: dict[str, Any]) -> tuple[str | None, str | None, str | None]: ...
    def run_setup_command(self, cmd: str, timeout_sec: int) -> subprocess.CompletedProcess[str]: ...
    def lock_files(self, exec_dir: Path, rel_files: list[str]) -> tuple[str | None, str | None, str | None]: ...
    def run_test_command(self, cmd: str, timeout_sec: int) -> subprocess.CompletedProcess[str]: ...
    def cleanup(self) -> None: ...


class _LocalSandbox:
    def __init__(self) -> None:
        self._exec_dir: Path | None = None
        self._env = os.environ.copy()
        self._env.pop("OPENROUND_API_TOKEN", None)
        self._env.setdefault("PYTHONIOENCODING", "utf-8")

    def prepare(self, exec_dir: Path, manifest: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
        self._exec_dir = exec_dir
        return None, None, None

    def _run(self, cmd: str, timeout_sec: int) -> subprocess.CompletedProcess[str]:
        assert self._exec_dir is not None
        return subprocess.run(
            cmd,
            cwd=self._exec_dir,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            env=self._env,
        )

    def run_setup_command(self, cmd: str, timeout_sec: int) -> subprocess.CompletedProcess[str]:
        return self._run(cmd, timeout_sec)

    def lock_files(self, exec_dir: Path, rel_files: list[str]) -> tuple[str | None, str | None, str | None]:
        for rel_file in rel_files:
            os.chmod(exec_dir / rel_file, 0o444)
        return None, None, None

    def run_test_command(self, cmd: str, timeout_sec: int) -> subprocess.CompletedProcess[str]:
        return self._run(cmd, timeout_sec)

    def cleanup(self) -> None:
        if self._exec_dir is not None:
            _make_tree_writable(self._exec_dir)


class _DockerSandbox:
    def __init__(
        self,
        assessment_id: str | None,
        revision: int | None,
        *,
        shared_tag: str | None = None,
        cleanup_tag: bool = True,
    ) -> None:
        self._assessment_id = assessment_id
        self._revision = revision
        self._container_name = f"openround-verify-{uuid.uuid4().hex[:12]}"
        self._built_tag: str | None = shared_tag
        self._cleanup_tag = cleanup_tag
        self._exec_dir: Path | None = None
        self._container_started = False

    @property
    def built_tag(self) -> str | None:
        return self._built_tag

    def prepare(self, exec_dir: Path, manifest: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
        self._exec_dir = exec_dir
        docker_cfg = manifest["docker"]
        timeout_sec = manifest["timeout_sec"]

        if "dockerfile" in docker_cfg:
            if self._built_tag is None:
                raw = f"{(self._assessment_id or 'local').lower()}-{self._revision or 0}-{uuid.uuid4().hex[:8]}"
                self._built_tag = f"openround-verify:{DOCKER_TAG_SAFE_RE.sub('-', raw).strip('.-') or 'local'}"
                df_rel = PurePosixPath(Path(docker_cfg["dockerfile"]).as_posix()).as_posix()
                try:
                    proc = subprocess.run(
                        ["docker", "build", "-t", self._built_tag, "-f", df_rel, "--", "."],
                        cwd=exec_dir,
                        capture_output=True,
                        text=True,
                        timeout=max(timeout_sec, 180),
                    )
                except subprocess.TimeoutExpired as exc:
                    return "DOCKER_BUILD_TIMEOUT", f"docker build timed out after {max(timeout_sec, 180)}s", _tail_logs(
                        exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout,
                        exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr,
                    )
                if proc.returncode != 0:
                    return "DOCKER_BUILD_FAILED", f"docker build exited with code {proc.returncode}", _tail_logs(proc.stdout, proc.stderr)
            image_ref = self._built_tag
        else:
            image_ref = docker_cfg["image"]
            if subprocess.run(["docker", "image", "inspect", "--", image_ref], capture_output=True, timeout=10).returncode != 0:
                try:
                    pull = subprocess.run(
                        ["docker", "pull", "--", image_ref],
                        capture_output=True,
                        text=True,
                        timeout=max(timeout_sec, 180),
                    )
                except subprocess.TimeoutExpired as exc:
                    return "DOCKER_PULL_TIMEOUT", f"docker pull '{image_ref}' timed out", _tail_logs(
                        exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout,
                        exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr,
                    )
                if pull.returncode != 0:
                    return "DOCKER_PULL_FAILED", f"docker pull '{image_ref}' failed with code {pull.returncode}", _tail_logs(pull.stdout, pull.stderr)

        sleep_sec = timeout_sec * 2 + 60
        start = subprocess.run(
            [
                "docker", "run", "-d", "--rm", "--name", self._container_name,
                "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--memory=2g", "--cpus=2", "--pids-limit=256",
                "--network=bridge", "-v", f"{exec_dir.resolve()}:/workspace",
                "-w", "/workspace", image_ref, "sh", "-c", f"sleep {sleep_sec}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if start.returncode != 0:
            return "DOCKER_RUN_FAILED", f"Failed to start container (exit {start.returncode})", _tail_logs(start.stdout, start.stderr)
        self._container_started = True
        return None, None, None

    def run_setup_command(self, cmd: str, timeout_sec: int) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", "exec", self._container_name, "sh", "-c", cmd],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )

    def lock_files(self, exec_dir: Path, rel_files: list[str]) -> tuple[str | None, str | None, str | None]:
        posix_locked = [PurePosixPath(Path(p).as_posix()).as_posix() for p in rel_files]
        parent_dirs = sorted(
            {
                "/workspace"
                if PurePosixPath(p).parent == PurePosixPath(".")
                else f"/workspace/{PurePosixPath(p).parent.as_posix()}"
                for p in posix_locked
            }
        )
        steps = [
            (
                "DOCKER_LOCK_FAILED",
                "Failed to set workspace permissions",
                ["docker", "exec", self._container_name, "chmod", "-R", "a+rwX", "/workspace"],
            ),
            (
                "DOCKER_LOCK_FAILED",
                "Failed to set sticky bit on locked test parent directories",
                ["docker", "exec", self._container_name, "chown", "0:0", "--", *parent_dirs],
            ),
            (
                "DOCKER_LOCK_FAILED",
                "Failed to protect locked test parent directories",
                ["docker", "exec", self._container_name, "chmod", "1777", "--", *parent_dirs],
            ),
            (
                "DOCKER_LOCK_FAILED",
                "Failed to chown locked_test_files to root",
                ["docker", "exec", self._container_name, "chown", "0:0", "--", *posix_locked],
            ),
            (
                "DOCKER_LOCK_FAILED",
                "Failed to chmod locked_test_files read-only",
                ["docker", "exec", self._container_name, "chmod", "444", "--", *posix_locked],
            ),
            (
                "DOCKER_NETWORK_ISOLATION_FAILED",
                "Failed to disconnect bridge network before test execution",
                ["docker", "network", "disconnect", "bridge", self._container_name],
            ),
        ]
        for err_code, err_msg, cmd in steps:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if proc.returncode != 0:
                return err_code, f"{err_msg} (exit {proc.returncode})", _tail_logs(proc.stdout, proc.stderr)
        for rel_file in rel_files:
            os.chmod(exec_dir / rel_file, 0o444)
        return None, None, None

    def run_test_command(self, cmd: str, timeout_sec: int) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", "exec", "--user", "1000:1000", "-e", "HOME=/tmp", self._container_name, "sh", "-c", cmd],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )

    def cleanup(self) -> None:
        if self._container_started:
            subprocess.run(["docker", "rm", "-f", self._container_name], capture_output=True, timeout=15)
        if self._built_tag and self._cleanup_tag:
            subprocess.run(["docker", "rmi", "-f", self._built_tag], capture_output=True, timeout=15)
        if self._exec_dir is not None:
            _make_tree_writable(self._exec_dir)


def _execute_in_sandbox(
    *,
    backend: _SandboxBackend,
    exec_dir: Path,
    manifest: dict[str, Any],
    checks: VerificationChecks,
    title: str,
) -> tuple[VerificationResult | None, int | None, str]:
    """Unified Gate 3 & 4 runner for both Docker and local sandboxes."""
    timeout_sec = manifest["timeout_sec"]
    skip_setup = os.environ.get("OPENROUND_SKIP_SETUP") == "1"

    try:
        err_code, err_msg, prep_logs = backend.prepare(exec_dir, manifest)
        if err_code is not None:
            return (
                _make_failure(
                    failed_gate="SETUP_OR_DOCKER_GATE",
                    error_code=err_code,
                    errors=[err_msg or "Sandbox preparation failed"],
                    checks=checks,
                    title=title,
                    logs_tail=prep_logs,
                ),
                None,
                "",
            )
        checks["docker_build_passed"] = True

        if not skip_setup:
            try:
                setup_proc = backend.run_setup_command(manifest["setup_command"], timeout_sec)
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

        lock_err_code, lock_err_msg, lock_logs = backend.lock_files(exec_dir, manifest["locked_test_files"])
        if lock_err_code is not None:
            return (
                _make_failure(
                    failed_gate="SETUP_OR_DOCKER_GATE",
                    error_code=lock_err_code,
                    errors=[lock_err_msg or "Failed to lock test files"],
                    checks=checks,
                    title=title,
                    logs_tail=lock_logs,
                ),
                None,
                "",
            )
        try:
            test_proc = backend.run_test_command(manifest["test_command"], timeout_sec)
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

        combined = "\n".join(part for part in (test_proc.stdout, test_proc.stderr) if part)
        return None, test_proc.returncode, combined
    finally:
        backend.cleanup()


def verify_archive(
    s3_archive_uri: str,
    storage_dir: str | Path | None = None,
    assessment_id: str | None = None,
    revision: int | None = None,
    runner_mode: str | None = None,
    on_gate: Callable[[str], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> VerificationResult:
    """Pull an assessment archive from storage and execute all 4 verification gates."""
    resolved_storage = get_storage_dir(storage_dir)

    def _report_gate(name: str) -> None:
        if on_gate is not None:
            on_gate(name)

    def _cancelled() -> bool:
        return is_cancelled is not None and is_cancelled()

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

        _report_gate("HYGIENE_GATE")
        err_code, err_msg = _run_hygiene_gate(archive_path, clean_dir)
        if err_code is not None:
            return _make_failure(
                failed_gate="HYGIENE_GATE",
                error_code=err_code,
                errors=[err_msg or "Hygiene gate failed"],
                checks=checks,
            )
        checks["hygiene_gate_passed"] = True

        _report_gate("MANIFEST_GATE")
        manifest, err_code, manifest_errors = _run_manifest_gate(clean_dir)
        parsed_title = manifest.get("title") if isinstance(manifest, dict) and isinstance(manifest.get("title"), str) else None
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
        elif _is_docker_available():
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

        ref_dir_rel: str | None = manifest.get("reference_solution_dir")
        starter_backend = (
            _DockerSandbox(assessment_id, revision, cleanup_tag=(not ref_dir_rel))
            if docker_mode == "docker"
            else _LocalSandbox()
        )

        if _cancelled():
            return _make_failure(
                failed_gate="MANIFEST_GATE",
                error_code="VERIFICATION_SUPERSEDED",
                errors=["Verification superseded by a newer revision or request"],
                checks=checks,
                title=title,
            )

        _report_gate("SETUP_OR_DOCKER_GATE")
        shutil.copytree(clean_dir, exec_dir)
        if ref_dir_rel and (exec_dir / ref_dir_rel).exists():
            shutil.rmtree(exec_dir / ref_dir_rel)

        shared_docker_tag: str | None = None
        try:
            failure_res, exit_code, test_output = _execute_in_sandbox(
                backend=starter_backend,
                exec_dir=exec_dir,
                manifest=manifest,
                checks=checks,
                title=title,
            )
            if isinstance(starter_backend, _DockerSandbox):
                shared_docker_tag = starter_backend.built_tag

            if failure_res is not None:
                return failure_res

            assert exit_code is not None
            logs_tail = _tail_logs(test_output)
            _report_gate("TEST_GATE")

            if _cancelled():
                return _make_failure(
                    failed_gate="TEST_GATE",
                    error_code="VERIFICATION_SUPERSEDED",
                    errors=["Verification superseded by a newer revision or request"],
                    checks=checks,
                    title=title,
                    logs_tail=logs_tail,
                )

            if _is_command_not_found(exit_code, test_output):
                return _make_failure(
                    failed_gate="TEST_GATE",
                    error_code="TEST_RUNNER_NOT_FOUND",
                    errors=[f"test_command runner executable not found (exit code {exit_code})"],
                    checks=checks,
                    title=title,
                    logs_tail=logs_tail,
                )
            if _is_harness_error(exit_code, test_output):
                return _make_failure(
                    failed_gate="TEST_GATE",
                    error_code="TEST_HARNESS_ERROR",
                    errors=[f"Test harness/collection failed (exit code {exit_code})"],
                    checks=checks,
                    title=title,
                    logs_tail=logs_tail,
                )

            actual_outcome = "pass" if exit_code == 0 else "fail"
            checks["actual_starter_outcome"] = actual_outcome
            checks["tests_summary"] = _extract_tests_summary(test_output, exit_code)

            if actual_outcome != expected_outcome:
                code = "UNEXPECTED_STARTER_PASS" if expected_outcome == "fail" else "STARTER_TESTS_FAILED"
                return _make_failure(
                    failed_gate="TEST_GATE",
                    error_code=code,
                    errors=[f"Expected starter outcome '{expected_outcome}', but test_command exited with code {exit_code}"],
                    checks=checks,
                    title=title,
                    logs_tail=logs_tail,
                )

            checks["test_execution_valid"] = True

            if ref_dir_rel:
                if _cancelled():
                    return _make_failure(
                        failed_gate="TEST_GATE",
                        error_code="VERIFICATION_SUPERSEDED",
                        errors=["Verification superseded by a newer revision or request"],
                        checks=checks,
                        title=title,
                        logs_tail=logs_tail,
                    )
                ref_exec_dir = tmp_root / "ref_exec"
                shutil.copytree(clean_dir, ref_exec_dir)
                _apply_reference_solution_overlay(ref_exec_dir, ref_dir_rel)
                ref_checks: VerificationChecks = dict(checks)
                ref_backend = (
                    _DockerSandbox(assessment_id, revision, shared_tag=shared_docker_tag, cleanup_tag=True)
                    if docker_mode == "docker"
                    else _LocalSandbox()
                )
                ref_failure, ref_exit_code, ref_output = _execute_in_sandbox(
                    backend=ref_backend,
                    exec_dir=ref_exec_dir,
                    manifest=manifest,
                    checks=ref_checks,
                    title=title,
                )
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
        finally:
            if ref_dir_rel and shared_docker_tag:
                subprocess.run(["docker", "rmi", "-f", shared_docker_tag], capture_output=True, timeout=15)

        # Write candidate_bundle.tar.gz only after all verification checks pass.
        bundle_path = archive_path.parent / "candidate_bundle.tar.gz"
        checks["stripped_evaluator_files"] = _create_candidate_bundle(
            clean_dir,
            bundle_path,
            reference_solution_dir=ref_dir_rel,
        )
        storage_root = resolved_storage.resolve()
        resolved_bundle = bundle_path.resolve()
        if resolved_bundle.is_relative_to(storage_root):
            checks["candidate_bundle_uri"] = f"local-s3://{resolved_bundle.relative_to(storage_root).as_posix()}"

        return {
            "status": "verified",
            "title": title,
            "checks": checks,
            "failed_gate": None,
            "error_code": None,
            "errors": [],
            "logs_tail": logs_tail,
        }
