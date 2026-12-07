"""Safe NDCG/Recall@k evaluation and SQLite WAL audit ledger persistence."""

from __future__ import annotations

import json
import math
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from surgical_suture_recall.core import (
    ReasonCode,
    SterileSQLiteStore,
    atomic_write_json,
)
from surgical_suture_recall.eto_sterile_ban_gate.contracts import BanDecision
from surgical_suture_recall.suture_ips_calibrator.contracts import CalibrationResult
from surgical_suture_recall.suture_recall_audit.contracts import (
    BatchEvalSummary,
    ProcurementAuditRecord,
    QueryEvalCase,
    QueryEvalMetrics,
)


def compute_safe_query_metrics(case: QueryEvalCase) -> QueryEvalMetrics:
    """Compute NDCG@k, Recall@k, MRR, and BanLeakageRate with empty-relevant guard."""
    k = max(1, int(case.k))
    top_ranked = list(case.ranked_skus[:k])
    rel_set = set(case.relevant_skus)
    banned_set = set(case.banned_skus)

    leakage = (
        sum(1 for sku in top_ranked if sku in banned_set) / len(top_ranked)
        if top_ranked
        else 0.0
    )

    if not rel_set:
        return QueryEvalMetrics(
            query_id=case.query_id,
            status_code=ReasonCode.EMPTY_RELEVANT_SET.value,
            ndcg_at_k=0.0,
            recall_at_k=0.0,
            mrr=0.0,
            ban_leakage_rate=round(leakage, 6),
            relevant_count=0,
            hit_count=0,
            k=k,
        )

    dcg = 0.0
    hit_count = 0
    mrr = 0.0
    for idx, sku in enumerate(top_ranked, start=1):
        if sku in rel_set:
            hit_count += 1
            dcg += 1.0 / math.log2(idx + 1.0)
            if mrr == 0.0:
                mrr = 1.0 / idx

    ideal_hits = min(len(rel_set), k)
    idcg = sum(1.0 / math.log2(idx + 1.0) for idx in range(1, ideal_hits + 1))
    ndcg = dcg / idcg if idcg > 0.0 else 0.0
    recall = hit_count / len(rel_set)

    return QueryEvalMetrics(
        query_id=case.query_id,
        status_code=ReasonCode.VALID_EVAL_SET.value,
        ndcg_at_k=round(ndcg, 6),
        recall_at_k=round(recall, 6),
        mrr=round(mrr, 6),
        ban_leakage_rate=round(leakage, 6),
        relevant_count=len(rel_set),
        hit_count=hit_count,
        k=k,
    )


def summarize_eval_cases(cases: list[QueryEvalCase]) -> BatchEvalSummary:
    """Aggregate per-query metrics without dividing by zero when all/some relevant sets are empty."""
    per_query = tuple(compute_safe_query_metrics(case) for case in cases)
    total = len(per_query)
    if total == 0:
        return BatchEvalSummary(
            total_queries=0,
            valid_query_count=0,
            empty_relevant_count=0,
            macro_valid_ndcg=0.0,
            macro_all_ndcg=0.0,
            macro_valid_recall=0.0,
            macro_mrr=0.0,
            max_ban_leakage_rate=0.0,
            per_query=(),
        )

    valid_metrics = [m for m in per_query if m.status_code == ReasonCode.VALID_EVAL_SET.value]
    empty_count = total - len(valid_metrics)

    macro_valid_ndcg = (
        sum(m.ndcg_at_k for m in valid_metrics) / len(valid_metrics)
        if valid_metrics
        else 0.0
    )
    macro_valid_recall = (
        sum(m.recall_at_k for m in valid_metrics) / len(valid_metrics)
        if valid_metrics
        else 0.0
    )
    macro_mrr = (
        sum(m.mrr for m in valid_metrics) / len(valid_metrics)
        if valid_metrics
        else 0.0
    )
    macro_all_ndcg = sum(m.ndcg_at_k for m in per_query) / total
    max_leak = max(m.ban_leakage_rate for m in per_query)

    return BatchEvalSummary(
        total_queries=total,
        valid_query_count=len(valid_metrics),
        empty_relevant_count=empty_count,
        macro_valid_ndcg=round(macro_valid_ndcg, 6),
        macro_all_ndcg=round(macro_all_ndcg, 6),
        macro_valid_recall=round(macro_valid_recall, 6),
        macro_mrr=round(macro_mrr, 6),
        max_ban_leakage_rate=round(max_leak, 6),
        per_query=per_query,
    )


class RecallAuditLedger:
    """Persists dual procurement/ban manifests and policy propagation logs into SQLite WAL."""

    def __init__(self, db_store: SterileSQLiteStore, receipt_dir: Path | None = None) -> None:
        self._db = db_store
        self._receipt_dir = receipt_dir or db_store.db_path.parent

    def build_manifests(
        self,
        calibration: CalibrationResult,
        ban_decisions: dict[str, BanDecision],
    ) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]:
        """Construct eligible procurement list and full recalled/expired ban manifest."""
        eligible_list = tuple(
            {
                "rank": item.rank,
                "sku_id": item.sku_id,
                "lot_no": item.lot_no,
                "fused_score": item.fused_score,
                "calibrated_probability": item.calibrated_probability,
                "exposure_rank": item.exposure_rank,
                "ips_weight": item.ips_weight,
                "is_tail_boosted": item.is_tail_boosted,
                "sterile_status": ReasonCode.ELIGIBLE_ACTIVE.value,
            }
            for item in calibration.eligible_ranked
        )

        # Include both query-excluded banned items and all catalog lots flagged as banned
        banned_by_sku: dict[str, dict[str, Any]] = {}
        for ex in calibration.excluded_banned:
            banned_by_sku[ex.sku_id] = {
                "sku_id": ex.sku_id,
                "lot_no": ex.lot_no,
                "primary_reason_code": ex.primary_reason_code,
                "reason_detail": ex.reason_detail,
                "pre_gate_fused_score": ex.pre_gate_fused_score,
                "source": "CANDIDATE_INTERCEPTED",
            }
        for sku_id, dec in sorted(ban_decisions.items()):
            if dec.is_banned and sku_id not in banned_by_sku:
                banned_by_sku[sku_id] = {
                    "sku_id": dec.sku_id,
                    "lot_no": dec.lot_no,
                    "primary_reason_code": dec.primary_reason_code,
                    "reason_detail": dec.reason_detail,
                    "pre_gate_fused_score": None,
                    "source": "CATALOG_LEDGER_BAN",
                }
        banned_manifest = tuple(banned_by_sku[k] for k in sorted(banned_by_sku))
        return eligible_list, banned_manifest

    def append_ledger_entry(
        self,
        event_kind: str,
        policy_version: int,
        policy_hash: str,
        payload: dict[str, Any],
    ) -> str:
        """Write an immutable JSON audit record into SQLite WAL audit_ledger."""
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        entry_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
        payload_str = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self._db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO audit_ledger (
                        entry_id, event_kind, policy_version, policy_hash, payload_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (entry_id, event_kind, policy_version, policy_hash, payload_str, now_iso),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return entry_id

    def export_run_receipt(self, filename: str, payload: dict[str, Any]) -> str:
        """Atomically export a JSON audit receipt to writable state directory."""
        written = atomic_write_json(self._receipt_dir / filename, payload)
        return str(written)

    def fetch_recent_entries(self, limit: int = 20) -> list[dict[str, Any]]:
        """Retrieve recent audit ledger entries ordered newest-first."""
        with self._db.connect() as conn:
            rows = conn.execute(
                """
                SELECT entry_id, event_kind, policy_version, policy_hash, payload_json, created_at
                FROM audit_ledger
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [
            {
                "entry_id": r["entry_id"],
                "event_kind": r["event_kind"],
                "policy_version": int(r["policy_version"]),
                "policy_hash": r["policy_hash"],
                "payload": json.loads(r["payload_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
