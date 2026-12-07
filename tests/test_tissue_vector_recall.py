"""Independent unit tests for M3 tissue_vector_recall."""

from __future__ import annotations

import decimal
import math
import unittest
from pathlib import Path

from surgical_suture_recall.core import load_json_file
from surgical_suture_recall.suture_spec_lexer import SutureSpecLexerService
from surgical_suture_recall.tissue_vector_recall import TissueVectorService


class TestTissueVectorRecall(unittest.TestCase):
    """Contract, tensile retention curve, and  numerical stability tests."""

    def setUp(self) -> None:
        self.lexer = SutureSpecLexerService()
        cat_path = Path(__file__).resolve().parents[1] / "sample_data/suture_catalog.json"
        raw = load_json_file(cat_path)
        self.records = self.lexer.normalize_catalog(raw["items"])
        self.service = TissueVectorService()
        self.service.index_catalog(self.records)

    def test_extreme_logits_logsumexp_vs_decimal(self) -> None:
        """Stabilized LogSumExp handles ±500 logits accurately vs Decimal Oracle."""
        logits = [-500.0, -120.0, 0.0, 498.5, 500.0]
        actual_lse = self.service.stable_logsumexp(logits, temperature=1.0)
        self.assertTrue(math.isfinite(actual_lse))

        # High-precision Decimal oracle
        decimal.getcontext().prec = 80
        m_dec = decimal.Decimal("500.0")
        exp_sum = sum((decimal.Decimal(str(x)) - m_dec).exp() for x in logits)
        oracle_lse = float(m_dec + exp_sum.ln())
        self.assertLess(abs(actual_lse - oracle_lse), 1e-6)

        probs = self.service.stable_softmax(logits, temperature=1.0)
        self.assertAlmostEqual(sum(probs), 1.0, places=6)
        self.assertTrue(all(math.isfinite(p) for p in probs))

    def test_long_tensile_retention_prefers_pds_for_60_day_tendon(self) -> None:
        parsed = self.lexer.parse_query("肌腱修复 0号 可吸收 1/2弧 圆针 36mm 需60天长期张力")
        res = self.service.recall(parsed, top_k=5)
        top_skus = [h.sku_id for h in res.hits[:3]]
        self.assertTrue(any("PDS" in sku for sku in top_skus))

    def test_short_subcuticular_cosmetic_prefers_monocryl(self) -> None:
        parsed = self.lexer.parse_query("皮肤真皮内美容缝合 4-0 反角针 16mm 可吸收 10天张力")
        res = self.service.recall(parsed, top_k=5)
        self.assertTrue(any("MONO" in h.sku_id for h in res.hits[:3]))

    def test_tensile_decay_half_life_exact_identity(self) -> None:
        ret_at_half = self.service.compute_tensile_retention(half_life_days=21.0, day=21.0)
        self.assertAlmostEqual(ret_at_half, 0.5, places=6)
        ret_zero = self.service.compute_tensile_retention(half_life_days=21.0, day=0.0)
        self.assertAlmostEqual(ret_zero, 1.0, places=6)

    def test_calibrated_affinity_probabilities_sum_bounded_and_finite(self) -> None:
        parsed = self.lexer.parse_query("2-0 PGLA 26mm 可吸收")
        res = self.service.recall(parsed, top_k=24, temperature=0.25)
        self.assertTrue(math.isfinite(res.logsumexp_partition))
        total_aff = sum(h.calibrated_affinity for h in res.hits)
        self.assertAlmostEqual(total_aff, 1.0, places=3)

    def test_empty_index_returns_safe_default(self) -> None:
        empty_svc = TissueVectorService()
        parsed = self.lexer.parse_query("2-0 PGLA")
        res = empty_svc.recall(parsed, top_k=5)
        self.assertEqual(res.hits, ())
        self.assertEqual(res.logsumexp_partition, float("-inf"))


if __name__ == "__main__":
    unittest.main()
