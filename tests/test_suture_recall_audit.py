"""Independent unit tests for M7 suture_recall_audit."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from surgical_suture_recall.core import ReasonCode, SterileSQLiteStore
from surgical_suture_recall.eto_sterile_ban_gate import BanDecision, SterileLotWindow
from surgical_suture_recall.suture_ips_calibrator import (
    CalibratedSutureRank,
    CalibrationDiagnostics,
    CalibrationResult,
    ExcludedBannedItem,
)
from surgical_suture_recall.suture_recall_audit import QueryEvalCase, SutureRecallAuditService


class TestSutureRecallAudit(unittest.TestCase):
    """Tests for  safe IR metrics, dual manifest generation, and audit ledger."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_store = SterileSQLiteStore(self.tmp_dir / "audit.sqlite3")
        self.service = SutureRecallAuditService(self.db_store, receipt_dir=self.tmp_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_empty_relevant_set_safe_ndcg_recall(self) -> None:
        """Queries with empty relevant_skus return 0.0 and EMPTY_RELEVANT_SET without 0/0."""
        empty_metrics = self.service.evaluate_ranking(
            query_id="Q-EMPTY",
            ranked_skus=["SKU-1", "SKU-2"],
            relevant_skus=[],
            banned_skus=["SKU-9"],
            k=5,
        )
        self.assertEqual(empty_metrics.status_code, ReasonCode.EMPTY_RELEVANT_SET.value)
        self.assertEqual(empty_metrics.ndcg_at_k, 0.0)
        self.assertEqual(empty_metrics.recall_at_k, 0.0)
        self.assertTrue(math.isfinite(empty_metrics.ndcg_at_k))

        # Batch consisting exclusively of empty-relevant queries also stays safe
        all_empty = self.service.evaluate_batch(
            [
                QueryEvalCase("Q-E1", ("SKU-1",), (), (), k=5),
                QueryEvalCase("Q-E2", (), (), (), k=5),
            ]
        )
        self.assertEqual(all_empty.empty_relevant_count, 2)
        self.assertEqual(all_empty.valid_query_count, 0)
        self.assertEqual(all_empty.macro_valid_ndcg, 0.0)
        self.assertEqual(all_empty.macro_all_ndcg, 0.0)

    def test_valid_ndcg_recall_and_mixed_batch_separation(self) -> None:
        summary = self.service.evaluate_batch(
            [
                QueryEvalCase("Q-PERFECT", ("A", "B", "C"), ("A", "B"), ("X",), k=5),
                QueryEvalCase("Q-NO-GT", ("A",), (), ("X",), k=5),
            ]
        )
        self.assertEqual(summary.valid_query_count, 1)
        self.assertEqual(summary.empty_relevant_count, 1)
        self.assertAlmostEqual(summary.macro_valid_ndcg, 1.0, places=6)
        self.assertAlmostEqual(summary.macro_valid_recall, 1.0, places=6)
        self.assertAlmostEqual(summary.macro_all_ndcg, 0.5, places=6)
        self.assertEqual(summary.max_ban_leakage_rate, 0.0)

    def test_ban_leakage_rate_detects_banned_sku_in_output(self) -> None:
        m = self.service.evaluate_ranking(
            query_id="Q-LEAK",
            ranked_skus=["SKU-BAD", "SKU-OK"],
            relevant_skus=["SKU-OK"],
            banned_skus=["SKU-BAD"],
            k=2,
        )
        self.assertAlmostEqual(m.ban_leakage_rate, 0.5, places=6)

    def test_record_procurement_run_builds_dual_manifests_and_persists_wal(self) -> None:
        cal = CalibrationResult(
            eligible_ranked=(
                CalibratedSutureRank(
                    rank=1,
                    sku_id="SKU-OK",
                    lot_no="LOT-OK",
                    bm25_raw=7.5,
                    bm25_zscore=1.1,
                    dense_raw=0.92,
                    dense_zscore=1.0,
                    rrf_score=1.0,
                    exposure_rank=18,
                    ips_weight=3.2,
                    snips_ctr=0.42,
                    fused_score=1.55,
                    calibrated_probability=1.0,
                    is_tail_boosted=True,
                ),
            ),
            excluded_banned=(
                ExcludedBannedItem(
                    sku_id="SKU-BI",
                    lot_no="LOT-BI",
                    primary_reason_code=ReasonCode.BI_FAILURE_RECALL.value,
                    reason_detail="BI阳性召回",
                    pre_gate_fused_score=1.60,
                ),
            ),
            diagnostics=CalibrationDiagnostics(
                policy_version=2,
                policy_hash="hash-v2",
                cache_status=ReasonCode.CACHE_MISS.value,
                logsumexp_value=1.55,
                entropy=0.0,
                eligible_count=1,
                banned_excluded_count=1,
                tail_items_promoted=1,
            ),
        )
        decisions = {
            "SKU-OK": BanDecision(
                "SKU-OK", "LOT-OK", False, ReasonCode.ELIGIBLE_ACTIVE.value, "ok",
                SterileLotWindow("LOT-OK", "2026-01-01T00:00:00Z", "2028-01-01T00:00:00Z", "2028-01-01T00:00:00Z", True, "ELIGIBLE_ACTIVE"),
            ),
            "SKU-BI": BanDecision(
                "SKU-BI", "LOT-BI", True, ReasonCode.BI_FAILURE_RECALL.value, "BI阳性召回",
                SterileLotWindow("LOT-BI", "2026-01-01T00:00:00Z", "2028-01-01T00:00:00Z", "2028-01-01T00:00:00Z", True, "ELIGIBLE_ACTIVE"),
            ),
        }
        rec = self.service.record_procurement_run("Q-RUN", "GENERAL_SURGERY", cal, decisions)
        self.assertEqual(len(rec.eligible_procurement_list), 1)
        self.assertEqual(len(rec.banned_lot_manifest), 1)
        entries = self.service.list_audit_entries(limit=5)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["entry_id"], rec.entry_id)

    def test_record_policy_propagation_and_export_receipt(self) -> None:
        eid = self.service.record_policy_propagation(
            policy_id="CSSD-POL",
            policy_version=2,
            policy_hash="hash-v2",
            invalidated_modules={"eto_sterile_ban_gate": 4, "needle_bm25_recall": 2},
            overlap_count=0,
        )
        self.assertTrue(eid.startswith("AUD-"))
        receipt = self.service.export_receipt("test_receipt.json", {"entry_id": eid})
        self.assertTrue(Path(receipt).is_file())

    def test_empty_batch_evaluation_returns_zero_summary(self) -> None:
        summary = self.service.evaluate_batch([])
        self.assertEqual(summary.total_queries, 0)
        self.assertEqual(summary.macro_valid_ndcg, 0.0)


if __name__ == "__main__":
    unittest.main()
