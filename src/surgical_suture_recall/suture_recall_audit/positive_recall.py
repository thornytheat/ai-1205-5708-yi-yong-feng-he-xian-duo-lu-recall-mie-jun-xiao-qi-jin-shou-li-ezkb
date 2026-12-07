"""Late positive report intake: recall-scope adjudication, isolation, and receipt tracing."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from surgical_suture_recall.core import (
    LotIsolationRegistry,
    SterileSQLiteStore,
    SutureRecallError,
    normalize_lot_fragment,
    parse_utc_timestamp,
)
from surgical_suture_recall.core.isolation_registry import (
    SCOPE_EXACT_MATCH,
    SCOPE_PREFIX_SUSPECT,
    STATUS_ACTIVE,
)
from surgical_suture_recall.suture_recall_audit.contracts import (
    LatePositiveReport,
    RecallOrder,
    RecallOrderLot,
    RecalledReceipt,
)
from surgical_suture_recall.suture_spec_lexer.contracts import SutureSpecRecord

MIN_PREFIX_FRAGMENT_LEN = 4
DISPOSITION_RECALLED = "RECALLED"
DISPOSITION_EXCLUDED_VERIFIED_UNRELATED = "EXCLUDED_VERIFIED_UNRELATED"
EVENT_POSITIVE_RECALL_ORDER = "POSITIVE_RECALL_ORDER"
EVENT_PROCUREMENT_RECOMMENDATION = "PROCUREMENT_RECOMMENDATION"


def _utc_now_iso() -> str:
    """Return current UTC time in the canonical audit ISO-8601 Z format."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class PositiveRecallRegistrar:
    """Adjudicates recall scope for late positive reports and commits them atomically."""

    def __init__(
        self,
        db_store: SterileSQLiteStore,
        isolation_registry: LotIsolationRegistry,
    ) -> None:
        self._db = db_store
        self._registry = isolation_registry
        self._lock = threading.Lock()

    def adjudicate_scope(
        self,
        report: LatePositiveReport,
        catalog_records: list[SutureSpecRecord],
    ) -> tuple[tuple[RecallOrderLot, ...], dict[str, Any]]:
        """Decide which catalog lots the report recalls: exact hits plus unverified prefix suspects.

        Exact normalized matches are always recalled. Lots merely sharing the reported
        fragment as a prefix are recalled immediately (stop-shipment must not wait for
        full verification) unless they were already verified unrelated, which keeps
        cleared batches available for ongoing surgical preparation.
        """
        fragment = normalize_lot_fragment(report.lot_fragment)
        if not fragment:
            raise SutureRecallError(
                "INVALID_LOT_FRAGMENT",
                f"Report {report.report_id} carries an empty or unusable lot fragment.",
                details={"report_id": report.report_id},
            )
        verified = {
            normalize_lot_fragment(v) for v in report.verified_unrelated_lot_nos if normalize_lot_fragment(v)
        }

        lots_to_skus: dict[str, list[str]] = {}
        for rec in catalog_records:
            lots_to_skus.setdefault(rec.lot_no, []).append(rec.sku_id)

        adjudicated: list[RecallOrderLot] = []
        exact_hits = 0
        prefix_recalled = 0
        verified_excluded = 0
        suppressed_prefix = 0
        for lot_no in sorted(lots_to_skus):
            norm_lot = normalize_lot_fragment(lot_no)
            sku_ids = tuple(sorted(lots_to_skus[lot_no]))
            if norm_lot == fragment:
                adjudicated.append(
                    RecallOrderLot(lot_no, sku_ids, SCOPE_EXACT_MATCH, DISPOSITION_RECALLED)
                )
                exact_hits += 1
            elif norm_lot.startswith(fragment):
                if len(fragment) < MIN_PREFIX_FRAGMENT_LEN:
                    suppressed_prefix += 1
                elif norm_lot in verified:
                    adjudicated.append(
                        RecallOrderLot(
                            lot_no, sku_ids, SCOPE_PREFIX_SUSPECT, DISPOSITION_EXCLUDED_VERIFIED_UNRELATED
                        )
                    )
                    verified_excluded += 1
                else:
                    adjudicated.append(
                        RecallOrderLot(lot_no, sku_ids, SCOPE_PREFIX_SUSPECT, DISPOSITION_RECALLED)
                    )
                    prefix_recalled += 1

        warnings: list[str] = []
        if suppressed_prefix:
            warnings.append("PREFIX_EXPANSION_DISABLED_FRAGMENT_TOO_SHORT")
        if not adjudicated:
            warnings.append("NO_CATALOG_LOT_MATCHED")
        if fragment in verified:
            warnings.append("VERIFIED_UNRELATED_IGNORED_FOR_EXACT_LOT")

        diagnostics: dict[str, Any] = {
            "normalized_fragment": fragment,
            "fragment_length": len(fragment),
            "exact_match_count": exact_hits,
            "prefix_suspect_recalled_count": prefix_recalled,
            "verified_unrelated_excluded_count": verified_excluded,
            "warnings": warnings,
        }
        return tuple(adjudicated), diagnostics

    def ingest(
        self,
        report: LatePositiveReport,
        catalog_records: list[SutureSpecRecord],
        policy_version: int,
        policy_hash: str,
    ) -> RecallOrder:
        """Commit report + recall order + isolations atomically; retries replay the stored order."""
        report_id = str(report.report_id).strip()
        if not report_id:
            raise SutureRecallError(
                "INVALID_REPORT_ID",
                "Late positive report requires a non-empty report_id.",
            )
        created_at = _utc_now_iso()
        effective_raw = (report.effective_from or report.reported_at or created_at).strip()
        try:
            effective_iso = parse_utc_timestamp(effective_raw).isoformat().replace("+00:00", "Z")
        except ValueError as exc:
            raise SutureRecallError(
                "INVALID_REPORT_TIMESTAMP",
                f"Report {report_id} has unparseable effective_from: {effective_raw}",
                details={"report_id": report_id, "effective_from": effective_raw},
            ) from exc
        normalized_report = replace(
            report,
            report_id=report_id,
            effective_from=effective_iso,
            reported_at=report.reported_at or created_at,
        )

        adjudicated, diagnostics = self.adjudicate_scope(normalized_report, catalog_records)
        recalled_lots = {lot.lot_no for lot in adjudicated if lot.disposition == DISPOSITION_RECALLED}
        order_id = f"RO-{hashlib.sha256(report_id.encode('utf-8')).hexdigest()[:12].upper()}"
        entry_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
        report_json = normalized_report.to_dict()

        with self._lock, self._db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                duplicate = conn.execute(
                    "SELECT 1 FROM positive_reports WHERE report_id = ?",
                    (report_id,),
                ).fetchone()
                if duplicate is not None:
                    conn.execute("ROLLBACK")
                    committed = False
                    order: RecallOrder | None = None
                else:
                    receipts = self._trace_recalled_receipts(conn, recalled_lots, effective_iso)
                    diagnostics["traced_receipt_count"] = len(receipts)
                    diagnostics["recalled_lot_count"] = len(recalled_lots)
                    order = RecallOrder(
                        order_id=order_id,
                        report_id=report_id,
                        effective_from=effective_iso,
                        created_at=created_at,
                        adjudicated_lots=adjudicated,
                        recalled_receipts=receipts,
                        idempotent_replay=False,
                        diagnostics=diagnostics,
                    )
                    order_payload = order.to_dict()
                    conn.execute(
                        """
                        INSERT INTO positive_reports (
                            report_id, reported_lot_fragment, effective_from, report_json, created_at
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            report_id,
                            normalized_report.lot_fragment,
                            effective_iso,
                            json.dumps(report_json, ensure_ascii=False, sort_keys=True),
                            created_at,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO recall_orders (order_id, report_id, order_json, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            order_id,
                            report_id,
                            json.dumps(order_payload, ensure_ascii=False, sort_keys=True),
                            created_at,
                        ),
                    )
                    for lot in adjudicated:
                        if lot.disposition != DISPOSITION_RECALLED:
                            continue
                        conn.execute(
                            """
                            INSERT INTO lot_isolations (
                                isolation_id, report_id, lot_no, sku_ids_json, scope_kind,
                                effective_from, status, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                f"ISO-{uuid.uuid4().hex[:12].upper()}",
                                report_id,
                                lot.lot_no,
                                json.dumps(list(lot.sku_ids), ensure_ascii=False),
                                lot.scope_kind,
                                effective_iso,
                                STATUS_ACTIVE,
                                created_at,
                            ),
                        )
                    conn.execute(
                        "INSERT OR IGNORE INTO isolation_meta (id, generation) VALUES (1, 0)"
                    )
                    conn.execute(
                        "UPDATE isolation_meta SET generation = generation + 1 WHERE id = 1"
                    )
                    conn.execute(
                        """
                        INSERT INTO audit_ledger (
                            entry_id, event_kind, policy_version, policy_hash, payload_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            entry_id,
                            EVENT_POSITIVE_RECALL_ORDER,
                            int(policy_version),
                            str(policy_hash),
                            json.dumps(order_payload, ensure_ascii=False, sort_keys=True),
                            created_at,
                        ),
                    )
                    conn.execute("COMMIT")
                    committed = True
            except sqlite3.Error:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        if not committed:
            stored = self._registry.recall_order_for_report(report_id)
            if stored is None:
                raise SutureRecallError(
                    "RECALL_ORDER_NOT_FOUND",
                    f"Report {report_id} was recorded but its recall order is missing.",
                    details={"report_id": report_id},
                )
            return replace(RecallOrder.from_dict(stored), idempotent_replay=True)
        assert order is not None
        return order

    def _trace_recalled_receipts(
        self,
        conn: sqlite3.Connection,
        recalled_lot_nos: set[str],
        effective_iso: str,
    ) -> tuple[RecalledReceipt, ...]:
        """Trace procurement receipts issued since effective_from that listed recalled lots.

        Runs inside the ingest transaction so every receipt committed before the
        isolation takes effect is captured; original receipts stay untouched.
        """
        if not recalled_lot_nos:
            return ()
        effective_dt = parse_utc_timestamp(effective_iso)
        rows = conn.execute(
            """
            SELECT entry_id, payload_json, created_at
            FROM audit_ledger
            WHERE event_kind = ?
            ORDER BY rowid
            """,
            (EVENT_PROCUREMENT_RECOMMENDATION,),
        ).fetchall()
        traced: list[RecalledReceipt] = []
        for row in rows:
            try:
                created_dt = parse_utc_timestamp(row["created_at"])
            except ValueError:
                continue
            if created_dt < effective_dt:
                continue
            payload = json.loads(row["payload_json"])
            eligible = payload.get("eligible_procurement_list", [])
            matched_lots = sorted(
                {str(item.get("lot_no")) for item in eligible if item.get("lot_no") in recalled_lot_nos}
            )
            if not matched_lots:
                continue
            matched_skus = tuple(
                sorted(
                    str(item.get("sku_id"))
                    for item in eligible
                    if item.get("lot_no") in recalled_lot_nos
                )
            )
            traced.append(
                RecalledReceipt(
                    entry_id=row["entry_id"],
                    query_id=str(payload.get("query_id", "")),
                    department=str(payload.get("department", "")),
                    created_at=row["created_at"],
                    matched_lot_nos=tuple(matched_lots),
                    matched_sku_ids=matched_skus,
                )
            )
        return tuple(traced)
