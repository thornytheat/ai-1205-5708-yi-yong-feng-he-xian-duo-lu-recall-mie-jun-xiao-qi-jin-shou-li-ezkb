"""Independent unit tests for M5 suture_ips_calibrator."""

from __future__ import annotations

import decimal
import math
import unittest
from pathlib import Path

from surgical_suture_recall.core import ReasonCode, load_json_file
from surgical_suture_recall.eto_sterile_ban_gate import BanDecision, SterileLotWindow
from surgical_suture_recall.needle_bm25_recall import BM25Hit
from surgical_suture_recall.suture_ips_calibrator import SutureIPSCalibratorService
from surgical_suture_recall.suture_spec_lexer import SutureSpecLexerService
from surgical_suture_recall.tissue_vector_recall import DenseRecallHit


class TestSutureIPSCalibrator(unittest.TestCase):
    """Contract,  scale invariance + IPS debiasing, and  tests."""

    def setUp(self) -> None:
        self.lexer = SutureSpecLexerService()
        cat_path = Path(__file__).resolve().parents[1] / "sample_data/suture_catalog.json"
        raw = load_json_file(cat_path)
        self.records = self.lexer.normalize_catalog(raw["items"])
        self.records_by_sku = {r.sku_id: r for r in self.records}
        self.calibrator = SutureIPSCalibratorService()

    def _eligible_decision(self, sku_id: str, lot_no: str) -> BanDecision:
        return BanDecision(
            sku_id=sku_id,
            lot_no=lot_no,
            is_banned=False,
            primary_reason_code=ReasonCode.ELIGIBLE_ACTIVE.value,
            reason_detail="ok",
            lot_window=SterileLotWindow(
                lot_no=lot_no,
                sterile_at="2026-01-01T00:00:00Z",
                declared_expires_at="2028-01-01T00:00:00Z",
                effective_expires_at="2028-01-01T00:00:00Z",
                in_window=True,
                boundary_reason=ReasonCode.ELIGIBLE_ACTIVE.value,
            ),
        )

    def test_scale_invariance_and_ips_tail_recall(self) -> None:
        """Multiplying BM25 raw scores by 1000x preserves exact fused ranking; IPS lifts tail."""
        head_sku = "SUT-PGLA-20-12T26-A"
        tail_sku = "SUT-PGLA-20-12T26-TAIL"
        third_sku = "SUT-PGA-30-12T22-A"

        bm25_base = (
            BM25Hit(head_sku, "ETO-202604-A01", 8.0, ("usp_gauge",), ("2-0",), 2.4),
            BM25Hit(tail_sku, "ETO-202607-A19", 7.9, ("usp_gauge",), ("2-0",), 2.4),
            BM25Hit(third_sku, "ETO-202605-C03", 3.5, ("material_family",), ("pga",), 0.0),
        )
        bm25_scaled = tuple(
            BM25Hit(h.sku_id, h.lot_no, h.raw_score * 1000.0, h.matched_fields, h.matched_terms, h.exact_spec_bonus)
            for h in bm25_base
        )
        dense_hits = (
            DenseRecallHit(tail_sku, "ETO-202607-A19", 0.96, 0.98, 0.97, 0.45),
            DenseRecallHit(head_sku, "ETO-202604-A01", 0.94, 0.96, 0.95, 0.42),
            DenseRecallHit(third_sku, "ETO-202605-C03", 0.72, 0.75, 0.73, 0.13),
        )
        decisions = {
            sku: self._eligible_decision(sku, self.records_by_sku[sku].lot_no)
            for sku in (head_sku, tail_sku, third_sku)
        }

        res_base = self.calibrator.calibrate_and_fuse(
            "sig-1", self.records_by_sku, bm25_base, dense_hits, decisions, policy_version=1, policy_hash="h1", top_k=3
        )
        res_scaled = self.calibrator.calibrate_and_fuse(
            "sig-1", self.records_by_sku, bm25_scaled, dense_hits, decisions, policy_version=1, policy_hash="h1", top_k=3
        )

        self.assertEqual(
            [r.sku_id for r in res_base.eligible_ranked],
            [r.sku_id for r in res_scaled.eligible_ranked],
        )
        # Tail item at exposure_rank 18 receives higher IPS weight and ranks #1 over head item
        self.assertEqual(res_base.eligible_ranked[0].sku_id, tail_sku)
        self.assertGreater(res_base.eligible_ranked[0].ips_weight, res_base.eligible_ranked[1].ips_weight)

    def test_extreme_logits_softmax_entropy(self) -> None:
        """Calibrator LogSumExp and softmax match Decimal precision at ±500 logits."""
        logits = [-500.0, -250.0, 499.0, 500.0]
        lse, probs, entropy = self.calibrator.softmax_with_entropy(logits, temperature=1.0)
        self.assertTrue(math.isfinite(lse))
        self.assertTrue(math.isfinite(entropy))
        self.assertAlmostEqual(sum(probs), 1.0, places=6)

        decimal.getcontext().prec = 80
        m = decimal.Decimal("500.0")
        oracle = float(m + sum((decimal.Decimal(str(x)) - m).exp() for x in logits).ln())
        self.assertLess(abs(lse - oracle), 1e-6)

    def test_banned_items_excluded_from_eligible_and_recorded_in_excluded(self) -> None:
        head_sku = "SUT-PGLA-20-12T26-A"
        bi_sku = "SUT-PGLA-20-12T26-B"
        bm25_hits = (
            BM25Hit(bi_sku, "ETO-202609-B14", 9.5, ("usp_gauge",), ("2-0",), 2.4),
            BM25Hit(head_sku, "ETO-202604-A01", 8.0, ("usp_gauge",), ("2-0",), 2.4),
        )
        dense_hits = (
            DenseRecallHit(bi_sku, "ETO-202609-B14", 0.98, 0.99, 0.98, 0.52),
            DenseRecallHit(head_sku, "ETO-202604-A01", 0.95, 0.97, 0.96, 0.48),
        )
        decisions = {
            head_sku: self._eligible_decision(head_sku, "ETO-202604-A01"),
            bi_sku: BanDecision(
                sku_id=bi_sku,
                lot_no="ETO-202609-B14",
                is_banned=True,
                primary_reason_code=ReasonCode.BI_FAILURE_RECALL.value,
                reason_detail="BI阳性召回",
                lot_window=SterileLotWindow(
                    lot_no="ETO-202609-B14",
                    sterile_at="2026-09-10T00:00:00Z",
                    declared_expires_at="2028-09-10T00:00:00Z",
                    effective_expires_at="2028-09-10T00:00:00Z",
                    in_window=True,
                    boundary_reason=ReasonCode.ELIGIBLE_ACTIVE.value,
                ),
            ),
        }
        res = self.calibrator.calibrate_and_fuse(
            "sig-ban", self.records_by_sku, bm25_hits, dense_hits, decisions, policy_version=1, policy_hash="h1", top_k=5
        )
        self.assertEqual([r.sku_id for r in res.eligible_ranked], [head_sku])
        self.assertEqual([b.sku_id for b in res.excluded_banned], [bi_sku])
        self.assertEqual(res.excluded_banned[0].primary_reason_code, ReasonCode.BI_FAILURE_RECALL.value)

    def test_welford_zscore_zero_variance_returns_zeros(self) -> None:
        zs = self.calibrator.zscore_normalize([1e5 + 3.0, 1e5 + 3.0, 1e5 + 3.0])
        self.assertEqual(zs, [0.0, 0.0, 0.0])

    def test_calibration_cache_hit_and_policy_invalidation(self) -> None:
        sku = "SUT-PGLA-20-12T26-A"
        bm25 = (BM25Hit(sku, "ETO-202604-A01", 6.0, ("usp_gauge",), ("2-0",), 2.4),)
        dense = (DenseRecallHit(sku, "ETO-202604-A01", 0.9, 0.9, 0.9, 1.0),)
        dec = {sku: self._eligible_decision(sku, "ETO-202604-A01")}
        r1 = self.calibrator.calibrate_and_fuse("sig-c", self.records_by_sku, bm25, dense, dec, 1, "h1", 3)
        r2 = self.calibrator.calibrate_and_fuse("sig-c", self.records_by_sku, bm25, dense, dec, 1, "h1", 3)
        self.assertEqual(r1.diagnostics.cache_status, ReasonCode.CACHE_MISS.value)
        self.assertEqual(r2.diagnostics.cache_status, ReasonCode.CACHE_HIT.value)

        evicted = self.calibrator.invalidate_for_policy(2, "h2")
        self.assertEqual(evicted, 1)
        self.assertEqual(self.calibrator.cached_size, 0)

    def test_empty_candidates_returns_clean_empty_calibration(self) -> None:
        res = self.calibrator.calibrate_and_fuse("sig-empty", self.records_by_sku, (), (), {}, 1, "h1", 5)
        self.assertEqual(res.eligible_ranked, ())
        self.assertEqual(res.excluded_banned, ())
        self.assertEqual(res.diagnostics.logsumexp_value, float("-inf"))


if __name__ == "__main__":
    unittest.main()
