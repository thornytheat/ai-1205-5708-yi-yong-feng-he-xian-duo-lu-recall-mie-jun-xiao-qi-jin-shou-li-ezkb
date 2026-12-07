"""Public service facade for suture recall auditing and safe IR metric evaluation."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from surgical_suture_recall.core import SterileSQLiteStore
from surgical_suture_recall.eto_sterile_ban_gate.contracts import BanDecision
from surgical_suture_recall.suture_ips_calibrator.contracts import CalibrationResult
from surgical_suture_recall.suture_recall_audit.contracts import (
    BatchEvalSummary,
    ProcurementAuditRecord,
    QueryEvalCase,
    QueryEvalMetrics,
)
from surgical_suture_recall.suture_recall_audit.recall_ledger import (
    RecallAuditLedger,
    compute_safe_query_metrics,
    summarize_eval_cases,
)


class SutureRecallAuditService:
    """Evaluates retrieval quality safely and persists procurement/ban audit manifests."""

    def __init__(self, db_store: SterileSQLiteStore, receipt_dir: Path | None = None) -> None:
        self._ledger = RecallAuditLedger(db_store=db_store, receipt_dir=receipt_dir)

    def evaluate_ranking(
        self,
        query_id: str,
        ranked_skus: tuple[str, ...] | list[str],
        relevant_skus: tuple[str, ...] | list[str],
        banned_skus: tuple[str, ...] | list[str] = (),
        k: int = 5,
    ) -> QueryEvalMetrics:
        """Compute NDCG@k, Recall@k, MRR, and ban leakage for a single query."""
        case = QueryEvalCase(
            query_id=query_id,
            ranked_skus=tuple(ranked_skus),
            relevant_skus=tuple(relevant_skus),
            banned_skus=tuple(banned_skus),
            k=k,
        )
        return compute_safe_query_metrics(case)

    def evaluate_batch(self, cases: list[QueryEvalCase]) -> BatchEvalSummary:
        """Evaluate a batch of queries with explicit empty-relevant-set separation."""
        return summarize_eval_cases(cases)

    def record_procurement_run(
        self,
        query_id: str,
        department: str,
        calibration: CalibrationResult,
        ban_decisions: dict[str, BanDecision],
    ) -> ProcurementAuditRecord:
        """Record dual procurement/ban manifests into SQLite WAL audit ledger."""
        eligible_list, banned_manifest = self._ledger.build_manifests(
            calibration=calibration,
            ban_decisions=ban_decisions,
        )
        diag_dict: dict[str, object] = {
            "cache_status": calibration.diagnostics.cache_status,
            "logsumexp_value": calibration.diagnostics.logsumexp_value,
            "entropy": calibration.diagnostics.entropy,
            "eligible_count": calibration.diagnostics.eligible_count,
            "banned_excluded_count": calibration.diagnostics.banned_excluded_count,
            "tail_items_promoted": calibration.diagnostics.tail_items_promoted,
        }
        payload = {
            "query_id": query_id,
            "department": department,
            "eligible_procurement_list": list(eligible_list),
            "banned_lot_manifest": list(banned_manifest),
            "diagnostics": diag_dict,
        }
        entry_id = self._ledger.append_ledger_entry(
            event_kind="PROCUREMENT_RECOMMENDATION",
            policy_version=calibration.diagnostics.policy_version,
            policy_hash=calibration.diagnostics.policy_hash,
            payload=payload,
        )
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        return ProcurementAuditRecord(
            entry_id=entry_id,
            query_id=query_id,
            department=department,
            policy_version=calibration.diagnostics.policy_version,
            policy_hash=calibration.diagnostics.policy_hash,
            eligible_procurement_list=eligible_list,
            banned_lot_manifest=banned_manifest,
            created_at=now_iso,
            diagnostics=diag_dict,
        )

    def record_policy_propagation(
        self,
        policy_id: str,
        policy_version: int,
        policy_hash: str,
        invalidated_modules: dict[str, int],
        overlap_count: int,
    ) -> str:
        """Implement AuditSinkProtocol to log policy-triggered cache invalidation across modules."""
        payload = {
            "policy_id": policy_id,
            "invalidated_modules": invalidated_modules,
            "overlap_count": overlap_count,
        }
        return self._ledger.append_ledger_entry(
            event_kind="POLICY_CACHE_PROPAGATION",
            policy_version=policy_version,
            policy_hash=policy_hash,
            payload=payload,
        )

    def export_receipt(self, filename: str, payload: dict[str, Any]) -> str:
        """Atomically export a JSON audit receipt to writable state directory."""
        return self._ledger.export_run_receipt(filename, payload)

    def list_audit_entries(self, limit: int = 20) -> list[dict[str, Any]]:
        """Query recent audit ledger records."""
        return self._ledger.fetch_recent_entries(limit=limit)
