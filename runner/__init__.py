"""OpenRound dedicated verification runner package."""

from runner.verifier import (
    MAX_ARCHIVE_BYTES,
    MAX_FILE_COUNT,
    MAX_SINGLE_FILE_BYTES,
    VerificationResult,
    verify_archive,
)
from runner.worker import (
    ensure_schema,
    get_connection,
    process_next_job,
    resolve_paths,
    run_forever,
)

__all__ = [
    "MAX_ARCHIVE_BYTES",
    "MAX_FILE_COUNT",
    "MAX_SINGLE_FILE_BYTES",
    "VerificationResult",
    "ensure_schema",
    "get_connection",
    "process_next_job",
    "resolve_paths",
    "run_forever",
    "verify_archive",
]
