"""Durable late-positive-report lot isolation registry (read side) over SQLite WAL."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from surgical_suture_recall.core.sterile_db import SterileSQLiteStore, parse_utc_timestamp

SCOPE_EXACT_MATCH = "EXACT_MATCH"
SCOPE_PREFIX_SUSPECT = "PREFIX_SUSPECT"
STATUS_ACTIVE = "ACTIVE"


def normalize_lot_fragment(value: str) -> str:
    """Normalize a lot number or fragment to uppercase alphanumerics for fuzzy comparison."""
    return "".join(ch for ch in str(value).upper() if ch.isalnum())


@dataclass(frozen=True)
class LotIsolation:
    """Single active lot isolation recorded from a late positive report."""

    isolation_id: str
    report_id: str
    lot_no: str
    sku_ids: tuple[str, ...]
    scope_kind: str
    effective_from: str
    status: str
    created_at: str


@dataclass(frozen=True)
class IsolationSnapshot:
    """Consistent point-in-time view of the isolation generation and active lot isolations."""

    generation: int
    isolations: tuple[LotIsolation, ...]

    def isolated_lot_nos_at(self, check_ts: str | datetime) -> frozenset[str]:
        """Return lot numbers whose isolation window [effective_from, +inf) covers check_ts."""
        check_dt = parse_utc_timestamp(check_ts)
        return frozenset(
            iso.lot_no
            for iso in self.isolations
            if iso.status == STATUS_ACTIVE and parse_utc_timestamp(iso.effective_from) <= check_dt
        )


class LotIsolationRegistry:
    """Read-only view over durable positive-report isolations shared by gate and pipeline."""

    def __init__(self, db_store: SterileSQLiteStore) -> None:
        self._db = db_store

    def generation(self) -> int:
        """Return the monotonic isolation generation bumped on every isolation commit."""
        with self._db.connect() as conn:
            row = conn.execute("SELECT generation FROM isolation_meta WHERE id = 1").fetchone()
        return int(row["generation"]) if row else 0

    def snapshot(self) -> IsolationSnapshot:
        """Read generation and active isolations inside one consistent SQLite read transaction."""
        with self._db.connect() as conn:
            conn.execute("BEGIN")
            try:
                gen_row = conn.execute(
                    "SELECT generation FROM isolation_meta WHERE id = 1"
                ).fetchone()
                rows = conn.execute(
                    """
                    SELECT isolation_id, report_id, lot_no, sku_ids_json, scope_kind,
                           effective_from, status, created_at
                    FROM lot_isolations
                    WHERE status = ?
                    ORDER BY lot_no
                    """,
                    (STATUS_ACTIVE,),
                ).fetchall()
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        generation = int(gen_row["generation"]) if gen_row else 0
        isolations = tuple(
            LotIsolation(
                isolation_id=r["isolation_id"],
                report_id=r["report_id"],
                lot_no=r["lot_no"],
                sku_ids=tuple(json.loads(r["sku_ids_json"])),
                scope_kind=r["scope_kind"],
                effective_from=r["effective_from"],
                status=r["status"],
                created_at=r["created_at"],
            )
            for r in rows
        )
        return IsolationSnapshot(generation=generation, isolations=isolations)

    def is_lot_isolated(self, lot_no: str, check_ts: str | datetime) -> bool:
        """Return True when lot_no is under active isolation at check_ts."""
        return lot_no in self.snapshot().isolated_lot_nos_at(check_ts)

    def recall_order_for_report(self, report_id: str) -> dict[str, Any] | None:
        """Fetch the persisted recall order payload for a report, or None when absent."""
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT order_json FROM recall_orders WHERE report_id = ?",
                (str(report_id),),
            ).fetchone()
        return json.loads(row["order_json"]) if row else None

    def list_recall_orders(self, limit: int = 20) -> list[dict[str, Any]]:
        """List persisted recall orders newest-first for the warehouse recall desk."""
        with self._db.connect() as conn:
            rows = conn.execute(
                """
                SELECT order_id, report_id, order_json, created_at
                FROM recall_orders
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [
            {
                "order_id": r["order_id"],
                "report_id": r["report_id"],
                "recall_order": json.loads(r["order_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def isolations_of_report(self, report_id: str) -> tuple[LotIsolation, ...]:
        """Return all isolation rows recorded for a given positive report."""
        with self._db.connect() as conn:
            rows = conn.execute(
                """
                SELECT isolation_id, report_id, lot_no, sku_ids_json, scope_kind,
                       effective_from, status, created_at
                FROM lot_isolations
                WHERE report_id = ?
                ORDER BY lot_no
                """,
                (str(report_id),),
            ).fetchall()
        return tuple(
            LotIsolation(
                isolation_id=r["isolation_id"],
                report_id=r["report_id"],
                lot_no=r["lot_no"],
                sku_ids=tuple(json.loads(r["sku_ids_json"])),
                scope_kind=r["scope_kind"],
                effective_from=r["effective_from"],
                status=r["status"],
                created_at=r["created_at"],
            )
            for r in rows
        )
