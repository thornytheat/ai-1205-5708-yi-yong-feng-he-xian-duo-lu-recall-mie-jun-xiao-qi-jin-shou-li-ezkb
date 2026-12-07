"""SQLite WAL persistence, atomic JSON snapshots, UTC parsing, and RO fallback."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterator


class ReasonCode(StrEnum):
    """Canonical decision, conflict, and audit reason codes across modules."""

    ELIGIBLE_ACTIVE = "ELIGIBLE_ACTIVE"
    BI_FAILURE_RECALL = "BI_FAILURE_RECALL"
    POSITIVE_LOT_ISOLATION = "POSITIVE_LOT_ISOLATION"
    ETO_RESIDUAL_OVERLIMIT = "ETO_RESIDUAL_OVERLIMIT"
    LOT_EXPIRED_BOUNDARY = "LOT_EXPIRED_BOUNDARY"
    LOT_NOT_YET_STERILIZED = "LOT_NOT_YET_STERILIZED"
    PACKAGING_BREACH_HOLD = "PACKAGING_BREACH_HOLD"
    DEPT_ALLOCATION_BLOCK = "DEPT_ALLOCATION_BLOCK"
    ABSORBABLE_MISMATCH = "ABSORBABLE_MISMATCH"
    STALE_POLICY_VERSION = "STALE_POLICY_VERSION"
    OVERLAPPING_EFFECTIVE_WINDOW = "OVERLAPPING_EFFECTIVE_WINDOW"
    EMPTY_RELEVANT_SET = "EMPTY_RELEVANT_SET"
    VALID_EVAL_SET = "VALID_EVAL_SET"
    CACHE_HIT = "CACHE_HIT"
    CACHE_INVALIDATED_POLICY_CHANGE = "CACHE_INVALIDATED_POLICY_CHANGE"
    CACHE_MISS = "CACHE_MISS"


class SutureRecallError(Exception):
    """Base error with structured code for CLI and HTTP API surfaces."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class StaleVersionError(SutureRecallError):
    """Raised when optimistic version check fails during policy mutation."""

    def __init__(self, expected_version: int, actual_version: int, policy_id: str) -> None:
        super().__init__(
            code=ReasonCode.STALE_POLICY_VERSION.value,
            message=(
                f"Policy {policy_id} optimistic lock failed: "
                f"expected version {expected_version}, actual version {actual_version}."
            ),
            details={
                "policy_id": policy_id,
                "expected_version": expected_version,
                "actual_version": actual_version,
            },
        )


class InvalidIntervalError(SutureRecallError):
    """Raised when a sterilization or rule effective interval is malformed."""

    def __init__(self, start_iso: str, end_iso: str, context: str = "") -> None:
        super().__init__(
            code="INVALID_HALF_OPEN_INTERVAL",
            message=f"Malformed half-open interval [{start_iso}, {end_iso}): {context}",
            details={"start": start_iso, "end": end_iso, "context": context},
        )


def parse_utc_timestamp(value: str | datetime) -> datetime:
    """Parse an ISO-8601 timestamp string or datetime into UTC-aware datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def compute_sha256_json(payload: Any) -> str:
    """Return deterministic SHA-256 hex digest over canonical JSON representation."""
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def resolve_writable_dir(preferred_dir: str | Path | None = None) -> Path:
    """Resolve a writable state directory, falling back to temp dir on read-only mounts."""
    candidates: list[Path] = []
    if preferred_dir is not None:
        candidates.append(Path(preferred_dir))
    env_dir = os.environ.get("SUTURE_STATE_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.append(Path(tempfile.gettempdir()) / "surgical_suture_recall")

    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / f".write_probe_{os.getpid()}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return candidate
        except OSError:
            continue
    raise SutureRecallError("STATE_DIR_UNWRITABLE", "No writable state directory available.")


def atomic_write_json(target_path: str | Path, payload: Any) -> Path:
    """Atomically write JSON via temp file + fsync + replace in a writable directory."""
    dest = Path(target_path)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        probe_dir = resolve_writable_dir(dest.parent)
        final_path = dest if probe_dir == dest.parent else probe_dir / dest.name
    except SutureRecallError:
        fallback_dir = resolve_writable_dir(None)
        final_path = fallback_dir / dest.name

    fd, tmp_name = tempfile.mkstemp(prefix=f".{final_path.name}.", suffix=".tmp", dir=str(final_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, final_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return final_path


def load_json_file(path: str | Path) -> Any:
    """Load UTF-8 JSON file cleanly."""
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


class SterileSQLiteStore:
    """SQLite WAL connection manager for policy versions, ban rules, and audit ledger."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        if db_path is None:
            base_dir = resolve_writable_dir(None)
            self.db_path = base_dir / "sterile_recall.sqlite3"
        else:
            candidate = Path(db_path)
            writable_parent = resolve_writable_dir(candidate.parent)
            self.db_path = candidate if writable_parent == candidate.parent else writable_parent / candidate.name
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Open a WAL-mode SQLite connection with explicit transaction management."""
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS policy_versions (
                    policy_id TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    policy_hash TEXT NOT NULL,
                    max_eto_residual_ppm REAL NOT NULL,
                    default_shelf_life_days INTEGER NOT NULL,
                    overlap_count INTEGER NOT NULL DEFAULT 0,
                    snapshot_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ban_rules (
                    policy_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    rule_id TEXT NOT NULL,
                    rule_type TEXT NOT NULL,
                    priority INTEGER NOT NULL,
                    lot_no TEXT,
                    material_family TEXT,
                    department TEXT,
                    effective_from TEXT NOT NULL,
                    effective_to TEXT NOT NULL,
                    action TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    PRIMARY KEY (policy_id, version, rule_id)
                );

                CREATE TABLE IF NOT EXISTS cache_invalidation_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    policy_id TEXT NOT NULL,
                    policy_version INTEGER NOT NULL,
                    policy_hash TEXT NOT NULL,
                    target_module TEXT NOT NULL,
                    evicted_entries INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_ledger (
                    entry_id TEXT PRIMARY KEY,
                    event_kind TEXT NOT NULL,
                    policy_version INTEGER NOT NULL,
                    policy_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS positive_reports (
                    report_id TEXT PRIMARY KEY,
                    reported_lot_fragment TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    report_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS recall_orders (
                    order_id TEXT PRIMARY KEY,
                    report_id TEXT NOT NULL UNIQUE,
                    order_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS lot_isolations (
                    isolation_id TEXT PRIMARY KEY,
                    report_id TEXT NOT NULL,
                    lot_no TEXT NOT NULL,
                    sku_ids_json TEXT NOT NULL,
                    scope_kind TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS isolation_meta (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    generation INTEGER NOT NULL
                );
                """
            )
