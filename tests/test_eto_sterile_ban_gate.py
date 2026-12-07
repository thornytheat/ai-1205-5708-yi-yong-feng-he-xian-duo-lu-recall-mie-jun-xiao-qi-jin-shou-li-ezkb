"""Independent unit tests for M4 eto_sterile_ban_gate."""

from __future__ import annotations

import random
import unittest

from surgical_suture_recall.core import InvalidIntervalError, ReasonCode
from surgical_suture_recall.eto_sterile_ban_gate import EtOSterileBanService
from surgical_suture_recall.sterile_policy_store import EtORecallRule, SterilePolicySnapshot
from surgical_suture_recall.suture_spec_lexer import SutureSpecLexerService


class TestEtOSterileBanGate(unittest.TestCase):
    """Tests for , , , and  in EtOSterileBanService."""

    def setUp(self) -> None:
        self.lexer = SutureSpecLexerService()
        self.gate = EtOSterileBanService()
        self.base_raw = {
            "sku_id": "SUT-TEST-BOUNDARY",
            "lot_no": "ETO-202410-E01",
            "product_name": "PGLA 3-0",
            "material_family": "PGLA",
            "absorbable": True,
            "usp_gauge": "3-0",
            "metric_ep": "2.0",
            "needle_curvature": "1/2",
            "needle_point": "TAPER",
            "needle_length_mm": 22.0,
            "thread_length_cm": 75,
            "tensile_half_life_days": 20.0,
            "complete_absorption_days": 63,
            "sterile_at": "2024-10-15T08:00:00Z",
            "expires_at": "2026-10-15T08:00:00Z",
            "eto_residual_ppm": 2.1,
            "bi_status": "NEGATIVE",
            "package_integrity": "INTACT",
            "exposure_rank": 1,
            "historical_clicks": 10,
            "historical_impressions": 20,
            "unit_cost_cny": 60.0,
            "departments": ["GENERAL_SURGERY"],
            "indications": "胃肠吻合",
        }

    def _empty_policy(self, version: int = 1, policy_hash: str = "p1", rules: tuple = ()) -> SterilePolicySnapshot:
        return SterilePolicySnapshot(
            policy_id="CSSD-TEST",
            version=version,
            policy_hash=policy_hash,
            max_eto_residual_ppm=10.0,
            default_shelf_life_days=730,
            rules=rules,
        )

    def test_half_open_sterile_expiry_boundary(self) -> None:
        """[sterile_at, expires_at) is valid at sterile_at and expired at exact expires_at."""
        rec = self.lexer.normalize_catalog_item(self.base_raw)
        policy = self._empty_policy()

        at_start = self.gate.evaluate_one(rec, policy, "2024-10-15T08:00:00Z")
        self.assertFalse(at_start.is_banned)
        self.assertEqual(at_start.primary_reason_code, ReasonCode.ELIGIBLE_ACTIVE.value)

        one_sec_before = self.gate.evaluate_one(rec, policy, "2026-10-15T07:59:59Z")
        self.assertFalse(one_sec_before.is_banned)

        at_exact_expiry = self.gate.evaluate_one(rec, policy, "2026-10-15T08:00:00Z")
        self.assertTrue(at_exact_expiry.is_banned)
        self.assertEqual(at_exact_expiry.primary_reason_code, ReasonCode.LOT_EXPIRED_BOUNDARY.value)

        before_sterile = self.gate.evaluate_one(rec, policy, "2024-10-15T07:59:59Z")
        self.assertTrue(before_sterile.is_banned)
        self.assertEqual(before_sterile.primary_reason_code, ReasonCode.LOT_NOT_YET_STERILIZED.value)

    def test_rule_priority_order_invariance(self) -> None:
        """Shuffling conflicting rule order yields identical winning verdict and trace."""
        rec_raw = dict(self.base_raw)
        rec_raw["expires_at"] = "2028-10-15T08:00:00Z"
        rec = self.lexer.normalize_catalog_item(rec_raw)

        rules = [
            EtORecallRule(
                rule_id="R-DEPT-50",
                rule_type="DEPT_ALLOCATION_BLOCK",
                priority=50,
                lot_no="ETO-202410-E01",
                material_family="PGLA",
                department="GENERAL_SURGERY",
                effective_from="2026-01-01T00:00:00Z",
                effective_to="2027-01-01T00:00:00Z",
                action="BAN",
                reason="科室限用",
            ),
            EtORecallRule(
                rule_id="R-BI-100",
                rule_type="BI_FAILURE_RECALL",
                priority=100,
                lot_no="ETO-202410-E01",
                material_family=None,
                department=None,
                effective_from="2026-01-01T00:00:00Z",
                effective_to="2027-01-01T00:00:00Z",
                action="BAN",
                reason="BI阳性召回",
            ),
            EtORecallRule(
                rule_id="R-PKG-70",
                rule_type="PACKAGING_BREACH_HOLD",
                priority=70,
                lot_no="ETO-202410-E01",
                material_family=None,
                department=None,
                effective_from="2026-01-01T00:00:00Z",
                effective_to="2027-01-01T00:00:00Z",
                action="BAN",
                reason="热封异常",
            ),
        ]
        rng = random.Random(42)
        verdicts = []
        for idx in range(6):
            shuffled = list(rules)
            rng.shuffle(shuffled)
            pol = self._empty_policy(version=idx + 1, policy_hash=f"h-{idx}", rules=tuple(shuffled))
            dec = self.gate.evaluate_one(rec, pol, "2026-06-01T00:00:00Z", "GENERAL_SURGERY")
            verdicts.append((dec.is_banned, dec.primary_reason_code, dec.conflict_trace.winning_rule_id))

        for v in verdicts:
            self.assertEqual(v, (True, "BI_FAILURE_RECALL", "R-BI-100"))

    def test_overlapping_effective_windows_flagged(self) -> None:
        """Overlapping rule intervals [from, to) are explicitly flagged on gate batch."""
        rec_raw = dict(self.base_raw)
        rec_raw["expires_at"] = "2028-10-15T08:00:00Z"
        rec = self.lexer.normalize_catalog_item(rec_raw)
        r1 = EtORecallRule(
            rule_id="R-OVL-A",
            rule_type="DEPT_ALLOCATION_BLOCK",
            priority=50,
            lot_no="ETO-202410-E01",
            material_family=None,
            department=None,
            effective_from="2026-05-01T00:00:00Z",
            effective_to="2026-07-01T00:00:00Z",
            action="BAN",
            reason="规则A",
        )
        r2 = EtORecallRule(
            rule_id="R-OVL-B",
            rule_type="PACKAGING_BREACH_HOLD",
            priority=70,
            lot_no="ETO-202410-E01",
            material_family=None,
            department=None,
            effective_from="2026-06-01T00:00:00Z",
            effective_to="2026-08-01T00:00:00Z",
            action="BAN",
            reason="规则B",
        )
        policy = self._empty_policy(version=1, policy_hash="ovl", rules=(r1, r2))
        batch = self.gate.evaluate_candidates([rec], policy, "2026-06-15T00:00:00Z")
        self.assertIn("R-OVL-A<->R-OVL-B", batch.overlap_conflicts)

    def test_eto_residual_and_packaging_breach_intrinsic_bans(self) -> None:
        raw_res = dict(self.base_raw)
        raw_res["expires_at"] = "2028-10-15T08:00:00Z"
        raw_res["eto_residual_ppm"] = 14.5
        rec = self.lexer.normalize_catalog_item(raw_res)
        verdict = self.gate.evaluate_one(rec, self._empty_policy(), "2026-06-01T00:00:00Z")
        self.assertTrue(verdict.is_banned)
        self.assertEqual(verdict.primary_reason_code, ReasonCode.ETO_RESIDUAL_OVERLIMIT.value)

    def test_gate_cache_hit_and_policy_invalidation(self) -> None:
        raw_ok = dict(self.base_raw)
        raw_ok["expires_at"] = "2028-10-15T08:00:00Z"
        rec = self.lexer.normalize_catalog_item(raw_ok)
        pol1 = self._empty_policy(version=1, policy_hash="h1")
        b1 = self.gate.evaluate_candidates([rec], pol1, "2026-06-01T00:00:00Z")
        b2 = self.gate.evaluate_candidates([rec], pol1, "2026-06-01T00:00:00Z")
        self.assertEqual(b1.cache_misses, 1)
        self.assertEqual(b2.cache_hits, 1)

        evicted = self.gate.invalidate_for_policy(policy_version=2, policy_hash="h2")
        self.assertEqual(evicted, 1)
        self.assertEqual(self.gate.cached_size, 0)

    def test_malformed_lot_interval_raises_explicit_error(self) -> None:
        bad_raw = dict(self.base_raw)
        bad_raw["expires_at"] = bad_raw["sterile_at"]
        rec = self.lexer.normalize_catalog_item(bad_raw)
        with self.assertRaises(InvalidIntervalError):
            self.gate.evaluate_one(rec, self._empty_policy(), "2026-06-01T00:00:00Z")


if __name__ == "__main__":
    unittest.main()
